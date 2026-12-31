"""Targeted output checks. Only the host can open an invocation scope."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

CHECKPOINT = "model.output.checkpoint"
CHANNELS = ("reasoning", "content")
CURRENT: ContextVar[Invocation | None] = ContextVar("checkpoint", default=None)


@dataclass(frozen=True)
class Checkpoint:
    subscription_id: str
    check_id: str
    snapshot_id: str
    phase: str
    channel: str
    start: int
    end: int
    committed: int
    streaming: bool
    final: bool
    checkpoint_state: Any = None
    last_background_result: Any = None
    in_flight: bool = False
    background_input: Any = None


@dataclass
class Invocation:
    data: Checkpoint
    service: Any
    owner: asyncio.Task = field(default_factory=asyncio.current_task)
    ops: Any = None
    returned: bool = False
    arrivals: int = 0
    authorized: Any = None
    invocation_guard: Any = None

    def live(self):
        return self.authorized is not None and self.authorized()


def checked(ops):
    inv = CURRENT.get()
    if inv is None or inv.owner is not asyncio.current_task() or ops is not inv.ops or inv.returned or not inv.live():
        raise PermissionError("Inactive output checkpoint")
    if inv.invocation_guard is not None and not inv.invocation_guard(ops):
        raise PermissionError("Output handler is no longer active")
    return inv.service


async def _terminal(event, ops, next_handler):
    inv = CURRENT.get()
    if inv is None or ops.trigger_context is not inv or inv.data is not event.event_input:
        raise PermissionError("Invalid output checkpoint")
    inv.arrivals += 1


def register(bus):
    bus.register_event_type(
        CHECKPOINT,
        lambda data, pattern: data.subscription_id == pattern.get("subscription_id"),
        _terminal,
        input_validator=lambda data: (
            isinstance(data, Checkpoint)
            and CURRENT.get() is not None
            and data is CURRENT.get().data
            and data.channel in CHANNELS
            and data.phase in ("scan", "background")
        ),
        output_validator=lambda result: result is None,
    )
