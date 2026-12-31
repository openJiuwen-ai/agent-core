"""One handler invocation. All effects except a live hold are staged."""

import asyncio
import json
import logging
from dataclasses import dataclass
from uuid import uuid4

from openjiuwen.core.events import Event
from openjiuwen.core.events.builtins.event_types.output_checkpoint import (
    CHECKPOINT,
    CURRENT,
    Checkpoint,
    Invocation,
)


@dataclass(frozen=True)
class Subscription:
    key: str
    channels: tuple[str, ...]
    start: int
    interval: int
    history: int
    final: bool
    continues: int
    revoked: asyncio.Event


@dataclass(frozen=True)
class Window:
    text: str
    start: int
    end: int
    committed: int


@dataclass(frozen=True)
class Ack:
    status: str
    start: int | None = None


def copied(data):
    encoded = json.dumps(data, allow_nan=False)
    if len(encoded) > 65536:
        raise ValueError("checkpoint state too large")
    return json.loads(encoded)


class Request:
    def __init__(self, lane, final, parent=None):
        self.lane = lane
        self.controller = lane.controller
        self.background = parent is not None
        self.window = parent.window if parent else lane.window()
        self.evidence = parent.evidence if parent else None
        self.plan = self.hold_at = self.suggestion = self.completed = None
        self.waiting = None
        self.active = True
        self.verified_end = None
        self.data = Checkpoint(
            lane.sub.key,
            parent.data.check_id if parent else uuid4().hex,
            uuid4().hex,
            "background" if parent else "scan",
            lane.name,
            self.window.start,
            self.window.end,
            self.window.committed,
            self.controller.streaming,
            final,
            None if parent else copied(lane.state),
            None if parent else json.loads(json.dumps(lane.result)),
            lane.job is not None,
            parent.plan[3] if parent else None,
        )
        self.inv = None

    def validate(self, channel):
        if not self.active or channel != self.lane.name or self.lane.sub.revoked.is_set():
            raise PermissionError("stale checkpoint")

    def read(self, snapshot_id, channel, latest):
        self.validate(channel)
        if snapshot_id != self.data.snapshot_id:
            raise PermissionError("invalid snapshot")
        if latest:
            if not self.background or self.lane.owner is not self:
                raise PermissionError("output not held")
            window = self.lane.window()
            self.verified_end = window.end
            return window
        return self.window

    def schedule(
        self, channel, *, at_chars=None, state=None, background=False, background_input=None, completed_state=None
    ):
        self.validate(channel)
        if self.background:
            if (
                self.completed is not None
                or completed_state is None
                or at_chars is not None
                or state is not None
                or background
                or background_input is not None
            ):
                return Ack("rejected")
            self.completed = copied(completed_state)
        else:
            if (
                self.plan is not None
                or completed_state is not None
                or type(background) is not bool
                or (at_chars is not None and (type(at_chars) is not int or at_chars <= self.data.end))
            ):
                return Ack("rejected")
            self.plan = (at_chars, copied(state), background, copied(background_input))
        return Ack("staged")

    async def hold(self, channel, evidence):
        self.validate(channel)
        lane = self.lane
        if lane.owner is self:
            return Ack("active", lane.held_at)
        if lane.owner is not None:
            return Ack("rejected")
        cut = evidence.get("start") if isinstance(evidence, dict) else None
        if type(cut) is not int or not self.window.start <= cut < self.window.end:
            return Ack("rejected")
        if not self.background:
            if self.hold_at is None:
                self.evidence = copied(evidence)
                self.hold_at = cut
            return Ack("staged")
        self.evidence = copied(evidence)
        self.waiting = asyncio.get_running_loop().create_future()
        self.controller.wake.set()
        return await self.waiting

    def stop(self, channel, cut, reason, evidence, steering):
        self.validate(channel)
        if (
            not self.background
            or self.lane.owner is not self
            or self.suggestion is not None
            or type(cut) is not int
            or not self.window.start <= cut < self.window.end
            or not isinstance(evidence, dict)
            or evidence.get("start") != cut
            or self.evidence != evidence
            or self.verified_end != self.lane.end
            or not isinstance(reason, str)
            or not reason
            or (steering is not None and (not isinstance(steering, str) or len(steering) > 2048))
        ):
            return Ack("rejected")
        self.suggestion = (cut, steering)
        return Ack("staged")

    async def dispatch(self, seconds):
        self.inv = Invocation(self.data, self)
        token = CURRENT.set(self.inv)
        try:
            async with asyncio.timeout(seconds):
                await self.controller.bus.trigger(
                    Event(CHECKPOINT, self.data), self.controller.ctx.session, trigger_context=self.inv
                )
            return self.inv.returned and self.inv.arrivals == 1 and self.inv.live()
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Output check skipped phase=%s error=%s", self.data.phase, type(error).__name__
            )
            return False
        finally:
            CURRENT.reset(token)
            self.active = False
