# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Core event definitions for ``telemetry.log`` and ``telemetry.mark``.

Both events carry one bounded telemetry payload, run the ordinary USER /
BUILTIN / CORE chain, and return ``None``. The CORE re-validates the final
record, rebuilds it with enum options folded to their value, and hands it to
the sink bound for this bus; a failing sink is logged, never raised, so a
telemetry failure cannot fail the business call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error, raise_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.telemetry import (
    SOURCE_KIND_UNKNOWN,
    TELEMETRY_LOG_EVENT_TYPE,
    TELEMETRY_MARK_EVENT_TYPE,
    TelemetryCallSource,
    TelemetryLogInput,
    TelemetryMarkInput,
    TelemetryRecord,
    check_telemetry_log_input,
    check_telemetry_mark_input,
    normalize_telemetry_props,
    resolve_telemetry_binding,
)
from openjiuwen.core.events.types import Event, EventInput, EventOutput, MatchPattern

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus


def match_log_pattern(event_input: EventInput, match_pattern: MatchPattern) -> bool:
    """Match all log inputs, or filter by the declared ``event_name``."""
    for key, value in match_pattern.items():
        if key != "event_name" or not isinstance(value, str):
            raise build_error(
                StatusCode.EVENTS_MATCH_INVALID,
                reason="telemetry.log patterns support event_name",
            )
    if not isinstance(event_input, TelemetryLogInput):
        return False
    declared = match_pattern.get("event_name")
    return declared is None or event_input.event_name == declared


def match_mark_pattern(event_input: EventInput, match_pattern: MatchPattern) -> bool:
    """Match all mark inputs, or filter by ``feature`` and ``kind`` (AND)."""
    for key, value in match_pattern.items():
        if key not in {"feature", "kind"} or not isinstance(value, str):
            raise build_error(
                StatusCode.EVENTS_MATCH_INVALID,
                reason="telemetry.mark patterns support feature and kind",
            )
    if not isinstance(event_input, TelemetryMarkInput):
        return False
    declared_feature = match_pattern.get("feature")
    declared_kind = match_pattern.get("kind")
    feature_matched = declared_feature is None or event_input.feature == declared_feature
    kind_matched = declared_kind is None or event_input.kind == declared_kind
    return feature_matched and kind_matched


def _log_input_validator(event_input: EventInput) -> bool:
    return check_telemetry_log_input(event_input) is None


def _mark_input_validator(event_input: EventInput) -> bool:
    return check_telemetry_mark_input(event_input) is None


def _output_validator(event_output: EventOutput | None) -> bool:
    return event_output is None


def _resolve_source(ops: EventHandlerOps | None) -> TelemetryCallSource:
    """Read the source bound by the telemetry entry from the CORE Ops view."""
    if ops is None:
        return TelemetryCallSource(SOURCE_KIND_UNKNOWN)
    trigger_context = getattr(ops, "trigger_context", None)
    if isinstance(trigger_context, TelemetryCallSource):
        return trigger_context
    return TelemetryCallSource(SOURCE_KIND_UNKNOWN)


def _resolve_session_id(ops: EventHandlerOps | None) -> str | None:
    if ops is None or ops.session_context is None:
        return None
    session_id = ops.session_context.session_id
    return session_id if isinstance(session_id, str) and session_id else None


async def _submit_record(
    bus: ExtensionEventBus,
    record: TelemetryRecord,
) -> None:
    binding = resolve_telemetry_binding(bus)
    if binding is None:
        return None
    try:
        await binding.backend.submit(record)
    except Exception as error:
        # Failure isolation: a broken backend must not fail the business call.
        logger.warning("telemetry: record submission failed - {}", error)
    return None


async def _core_log_handler(
    bus: ExtensionEventBus,
    event: Event,
    ops: EventHandlerOps | None,
    event_next: EventNext,
) -> None:
    """Validate the final log record and submit it to the bound sink."""
    del event_next
    binding = resolve_telemetry_binding(bus)
    if binding is None:
        return None
    failure = check_telemetry_log_input(event.event_input)
    if failure is not None:
        raise_error(
            StatusCode.EVENTS_PAYLOAD_INVALID,
            reason=f"telemetry.log CORE rejected the record: {failure}",
        )
    event_input = event.event_input
    record = TelemetryRecord(
        event_type=TELEMETRY_LOG_EVENT_TYPE,
        event_name=event_input.event_name,
        feature=None,
        kind=None,
        reason=None,
        props=normalize_telemetry_props(event_input.props),
        source=_resolve_source(ops),
        session_id=_resolve_session_id(ops),
    )
    return await _submit_record(bus, record)


async def _core_mark_handler(
    bus: ExtensionEventBus,
    event: Event,
    ops: EventHandlerOps | None,
    event_next: EventNext,
) -> None:
    """Validate the final mark record and submit it to the bound sink."""
    del event_next
    binding = resolve_telemetry_binding(bus)
    if binding is None:
        return None
    failure = check_telemetry_mark_input(event.event_input)
    if failure is not None:
        raise_error(
            StatusCode.EVENTS_PAYLOAD_INVALID,
            reason=f"telemetry.mark CORE rejected the record: {failure}",
        )
    event_input = event.event_input
    record = TelemetryRecord(
        event_type=TELEMETRY_MARK_EVENT_TYPE,
        event_name=None,
        feature=event_input.feature,
        kind=event_input.kind,
        reason=event_input.reason,
        props=normalize_telemetry_props(event_input.props),
        source=_resolve_source(ops),
        session_id=_resolve_session_id(ops),
    )
    return await _submit_record(bus, record)


def register(bus: ExtensionEventBus) -> None:
    """Register both telemetry event types and their CORE handlers."""

    async def core_log_handler(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> None:
        return await _core_log_handler(bus, event, ops, event_next)

    async def core_mark_handler(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> None:
        return await _core_mark_handler(bus, event, ops, event_next)

    bus.register_event_type(
        TELEMETRY_LOG_EVENT_TYPE,
        match_log_pattern,
        core_log_handler,
        input_validator=_log_input_validator,
        output_validator=_output_validator,
    )
    bus.register_event_type(
        TELEMETRY_MARK_EVENT_TYPE,
        match_mark_pattern,
        core_mark_handler,
        input_validator=_mark_input_validator,
        output_validator=_output_validator,
    )
