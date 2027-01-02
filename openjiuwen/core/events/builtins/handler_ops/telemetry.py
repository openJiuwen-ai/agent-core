# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Build ``ops.telemetry`` for plugin-facing telemetry submissions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.events import (
    OPS_BUILD_EVENT_TYPE,
    Event,
    EventHandlerOps,
    EventHandlerOpsBuilder,
    EventNext,
    HandlerLevel,
)
from openjiuwen.core.events.telemetry import emit_telemetry_log, emit_telemetry_mark

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus


class _TelemetryOps:
    """Own the Bus reference used by the telemetry Ops methods."""

    def __init__(self, bus: ExtensionEventBus) -> None:
        self._bus = bus

    async def log(
        self,
        ops: EventHandlerOps,
        event_name: str,
        *,
        props: Mapping[str, object] | None = None,
    ) -> None:
        """Submit one named analytics record through a new ``telemetry.log`` chain."""
        return await emit_telemetry_log(
            self._bus,
            event_name,
            props=props,
            package_metadata=ops.package_metadata,
            session=ops.session_context,
        )

    async def mark(
        self,
        ops: EventHandlerOps,
        feature: str,
        *,
        kind: str,
        reason: str | None = None,
        props: Mapping[str, object] | None = None,
    ) -> None:
        """Submit one feature-result record through a new ``telemetry.mark`` chain."""
        return await emit_telemetry_mark(
            self._bus,
            feature,
            kind=kind,
            reason=reason,
            props=props,
            package_metadata=ops.package_metadata,
            session=ops.session_context,
        )

    async def build(
        self,
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> EventHandlerOpsBuilder:
        """Add the ``telemetry`` namespace to the shared Ops builder."""
        del ops
        builder = await event_next(event)
        if not isinstance(builder, EventHandlerOpsBuilder):
            raise_error(StatusCode.EVENTS_OPS_INVALID, reason="unexpected ops.build output")
        builder.add_namespace("telemetry")
        builder.add_method("telemetry", "log", self.log)
        builder.add_method("telemetry", "mark", self.mark)
        return builder


def register(bus: ExtensionEventBus) -> None:
    """Register the telemetry Ops build handler."""
    telemetry_ops = _TelemetryOps(bus)
    bus.register_event_handler(
        OPS_BUILD_EVENT_TYPE,
        telemetry_ops.build,
        {},
        HandlerLevel.BUILTIN,
    )
