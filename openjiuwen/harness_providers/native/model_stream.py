# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Turn a DeepAgent's typed model stream updates into protocol item events.

The native harnesses use it when the host declares
``HostCapability.MODEL_STREAM_OBSERVATION``. Each output item the model writes
(``reasoning``, ``message``, ``function_call`` or a hosted-tool type) becomes one
``ItemLifecycleEvent`` sequence with the item's type: ``STARTED``, then for a
function call ``UPDATED`` events carrying its arguments in batches, then exactly
one ``COMPLETED`` whose ``data["status"]`` says how it ended. Text and reasoning
keep flowing as ``OutputEvent`` deltas, so they are not repeated here. Only a
model in Responses mode streams typed updates; with Chat Completions or another
API there are none, so a host gets no model items.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from openjiuwen.core.foundation.llm import ModelStreamEvent, ModelStreamEventKind
from openjiuwen.harness_protocol import ItemEventKind, ItemLifecycleEvent, freeze_json_object

# An arguments batch is sent once it holds this many UTF-8 bytes, or once its first
# delta is this old when the next update arrives.
ARGUMENTS_BATCH_BYTES = 1024
ARGUMENTS_BATCH_SECONDS = 0.2
# Status of an item closed by a broken stream, a stop, a restart or the turn's end.
INTERRUPTED_STATUS = "interrupted"

ItemEvent = tuple[ItemLifecycleEvent, str]
"""An item event and the envelope ``item_id`` it is emitted with."""

_CLOSING_KINDS = frozenset(
    {
        ModelStreamEventKind.RESPONSE_DONE,
        ModelStreamEventKind.RESPONSE_FAILED,
        ModelStreamEventKind.STREAM_INTERRUPTED,
    }
)


@dataclass
class _OpenItem:
    item_id: str
    provider_item_id: str | None
    item_type: str
    output_index: int | None
    call_id: str | None = None
    name: str | None = None
    arguments: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    pending_bytes: int = 0
    pending_since: float | None = None


class ModelStreamItems:
    """Item events for one turn's model stream updates.

    Envelope item ids are the provider's item ids, made unique within the turn: an
    id another item of the turn already uses gets a ``#n`` suffix, and an item
    without an id gets ``model-item:n``. ``data["provider_item_id"]`` then keeps the
    provider's id. Taken ids include those of earlier model items (a retried answer
    may reuse one), each tool item's id (its call id, see ``reserve``) and the call
    id of a model call, which its tool item will use.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._open: list[_OpenItem] = []
        self._used_ids: set[str] = set()
        self._unnamed = 0
        self._response_id: str | None = None

    @property
    def open_item_ids(self) -> tuple[str, ...]:
        """Envelope ids of the items started and not yet completed."""
        return tuple(item.item_id for item in self._open)

    def update(self, event: ModelStreamEvent) -> list[ItemEvent]:
        """The item events one update gives, after any arguments batch that is due."""
        events = self._flush_due()
        kind = event.kind
        if kind is ModelStreamEventKind.RESPONSE_STARTED:
            self._response_id = event.response_id
        elif kind is ModelStreamEventKind.ITEM_STARTED:
            events.append(self._start(event))
        elif kind is ModelStreamEventKind.ARGUMENTS_DELTA:
            events.extend(self._add_arguments(event))
        elif kind is ModelStreamEventKind.ITEM_DONE:
            item = self._find(event)
            if item is not None:
                events.extend(self._complete(item, {"status": event.status or "completed"}))
        elif kind in _CLOSING_KINDS:
            events.extend(self.close_all(_closing_status(event), reason=event.reason, message=event.message))
        return events

    def close_all(self, status: str, *, reason: str | None = None, message: str | None = None) -> list[ItemEvent]:
        """Complete every open item with ``status``, its arguments batch sent first; the response is over."""
        events: list[ItemEvent] = []
        for item in list(self._open):
            events.extend(self._complete(item, {"status": status, "reason": reason, "message": message}))
        self._response_id = None
        return events

    def reserve(self, item_id: str) -> None:
        """Mark an envelope id another item of the turn uses, so no model item takes it."""
        self._used_ids.add(item_id)

    def reserved_item_ids(self) -> list[str]:
        """Return the model and tool ids a resumed turn must keep reserved."""
        return sorted(self._used_ids)

    def _start(self, event: ModelStreamEvent) -> ItemEvent:
        item_type = event.item_type or "unknown"
        if event.call_id:
            self.reserve(event.call_id)
        item = _OpenItem(
            item_id=self._unique_id(event.item_id),
            provider_item_id=event.item_id,
            item_type=item_type,
            output_index=event.output_index,
            call_id=event.call_id,
            name=event.name,
        )
        self._open.append(item)
        data: dict[str, Any] = {
            "output_index": event.output_index,
            "call_id": event.call_id,
            "name": event.name,
            "tool_call_index": event.tool_call_index,
            "response_id": self._response_id,
        }
        if item.item_id != event.item_id:
            data["provider_item_id"] = event.item_id
        return _item_event(ItemEventKind.STARTED, item, data)

    def _add_arguments(self, event: ModelStreamEvent) -> list[ItemEvent]:
        item = self._find(event)
        if item is None or not event.delta:
            return []
        item.call_id = item.call_id or event.call_id
        item.name = item.name or event.name
        item.arguments.append(event.delta)
        item.pending.append(event.delta)
        item.pending_bytes += len(event.delta.encode("utf-8"))
        if item.pending_since is None:
            item.pending_since = self._clock()
        if item.pending_bytes >= ARGUMENTS_BATCH_BYTES:
            return self._flush(item)
        return []

    def _flush_due(self) -> list[ItemEvent]:
        now = self._clock()
        events: list[ItemEvent] = []
        for item in self._open:
            if item.pending_since is not None and now - item.pending_since >= ARGUMENTS_BATCH_SECONDS:
                events.extend(self._flush(item))
        return events

    @staticmethod
    def _flush(item: _OpenItem) -> list[ItemEvent]:
        if not item.pending:
            return []
        delta = "".join(item.pending)
        item.pending.clear()
        item.pending_bytes = 0
        item.pending_since = None
        return [_item_event(ItemEventKind.UPDATED, item, {"arguments_delta": delta})]

    def _complete(self, item: _OpenItem, data: dict[str, Any]) -> list[ItemEvent]:
        events = self._flush(item)
        self._open.remove(item)
        if item.arguments or item.item_type == "function_call":
            data = {**data, "call_id": item.call_id, "name": item.name, "arguments": "".join(item.arguments)}
        events.append(_item_event(ItemEventKind.COMPLETED, item, data))
        return events

    def _find(self, event: ModelStreamEvent) -> _OpenItem | None:
        """The open item an update belongs to: by provider id, else the latest open one of its type.

        An update with an id matches an item without one only when no item has its id
        (the provider named the item late); the item then takes that id.
        """
        if event.item_id:
            for item in self._open:
                if item.provider_item_id == event.item_id:
                    return item
        item_type = event.item_type or "unknown"
        for item in reversed(self._open):
            if item.item_type != item_type or (event.item_id and item.provider_item_id is not None):
                continue
            if event.output_index is None or item.output_index in (None, event.output_index):
                if event.item_id:
                    item.provider_item_id = event.item_id
                return item
        return None

    def _unique_id(self, provider_item_id: str | None) -> str:
        if provider_item_id is None:
            self._unnamed += 1
            base = f"model-item:{self._unnamed}"
        else:
            base = provider_item_id
        item_id = base
        suffix = 1
        while item_id in self._used_ids:
            suffix += 1
            item_id = f"{base}#{suffix}"
        self._used_ids.add(item_id)
        return item_id


def stream_event_from_payload(payload: Any) -> ModelStreamEvent | None:
    """Rebuild the update an ``llm_stream_event`` frame carries; None when it carries none."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("event"), Mapping):
        return None
    try:
        # JSON gives lists where the update had tuples; the model takes either.
        return ModelStreamEvent.model_validate(dict(payload["event"]))
    except ValueError:
        return None


def _closing_status(event: ModelStreamEvent) -> str:
    if event.kind is ModelStreamEventKind.STREAM_INTERRUPTED:
        return INTERRUPTED_STATUS
    if event.kind is ModelStreamEventKind.RESPONSE_FAILED:
        return event.status or "failed"
    return event.status or "completed"


def _item_event(kind: ItemEventKind, item: _OpenItem, data: dict[str, Any]) -> ItemEvent:
    values = {key: value for key, value in data.items() if value is not None}
    return ItemLifecycleEvent(kind=kind, item_type=item.item_type, data=freeze_json_object(values)), item.item_id


__all__ = [
    "ARGUMENTS_BATCH_BYTES",
    "ARGUMENTS_BATCH_SECONDS",
    "INTERRUPTED_STATUS",
    "ItemEvent",
    "ModelStreamItems",
    "stream_event_from_payload",
]
