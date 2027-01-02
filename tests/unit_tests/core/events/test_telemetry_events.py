# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the telemetry.log / telemetry.mark events, Ops and gate."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ValidationError
from openjiuwen.core.events import (
    OPS_BUILD_EVENT_TYPE,
    Event,
    ExtensionEventBus,
    TelemetryEnumOption,
    TelemetryLogInput,
    TelemetryMarkInput,
    bind_telemetry_backend,
    emit_telemetry_log,
    emit_telemetry_mark,
)
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.telemetry import (
    TELEMETRY_LOG_EVENT_TYPE,
    TELEMETRY_MARK_EVENT_TYPE,
    TelemetryRecord,
)
from openjiuwen.core.events.types import HandlerLevel, PackageMetadata, SessionContext


class _FakeSink:
    """Collect submitted records for assertions."""

    def __init__(self) -> None:
        self.records: list[TelemetryRecord] = []

    async def submit(self, record: TelemetryRecord) -> None:
        self.records.append(record)


class _RaisingSink:
    """Fail every submission to exercise CORE failure isolation."""

    async def submit(self, record: TelemetryRecord) -> None:
        raise RuntimeError("telemetry sink unavailable")


async def _bus_with_sink(sink: object | None = None) -> tuple[ExtensionEventBus, object]:
    """Build a bus whose telemetry backend is ``sink`` (fake by default)."""
    resolved = _FakeSink() if sink is None else sink
    bus = ExtensionEventBus()
    bind_telemetry_backend(bus, resolved)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus, resolved


async def _invoke_via_ops(
    bus: ExtensionEventBus,
    invoke: Callable[[EventHandlerOps], object],
    *,
    package_metadata: PackageMetadata | None = None,
    session: SessionContext | None = None,
) -> None:
    """Run ``invoke(ops)`` inside a throwaway USER handler on telemetry.log.

    The handler short-circuits, so only records submitted by ``invoke``
    itself reach the sink. The nested trigger excludes the active handler,
    which keeps the probe from re-entering itself.
    """

    async def probe(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        del event, event_next
        await invoke(ops)
        return None

    handler_id = bus.register_event_handler(
        TELEMETRY_LOG_EVENT_TYPE,
        probe,
        {},
        HandlerLevel.USER,
        package_metadata=package_metadata,
    )
    try:
        await emit_telemetry_log(bus, "probe_call", session=session)
    finally:
        bus.unregister_event_handler(handler_id)


@pytest.mark.asyncio
async def test_ops_log_and_mark_submit_one_record_each() -> None:
    bus, sink = await _bus_with_sink()
    package = PackageMetadata("pkg-1")

    async def invoke(ops: EventHandlerOps) -> None:
        log_result = await ops.telemetry.log("task_submitted_for_review")
        assert log_result is None
        await ops.telemetry.mark("report_check", kind="ok")

    await _invoke_via_ops(bus, invoke, package_metadata=package)
    assert len(sink.records) == 2
    log_record, mark_record = sink.records
    assert log_record.event_type == TELEMETRY_LOG_EVENT_TYPE
    assert log_record.event_name == "task_submitted_for_review"
    assert log_record.source.kind == "package"
    assert log_record.source.package_id == "pkg-1"
    assert log_record.source.component is None
    assert mark_record.event_type == TELEMETRY_MARK_EVENT_TYPE
    assert mark_record.feature == "report_check"
    assert mark_record.kind == "ok"
    assert mark_record.reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ok", "sad", "bad"])
async def test_mark_kinds_each_submit_exactly_one_record(kind: str) -> None:
    bus, sink = await _bus_with_sink()

    async def invoke(ops: EventHandlerOps) -> None:
        reason = None if kind == "ok" else "optional_check_unavailable"
        await ops.telemetry.mark("report_check", kind=kind, reason=reason)

    await _invoke_via_ops(bus, invoke)
    assert len(sink.records) == 1
    record = sink.records[0]
    assert record.kind == kind
    if kind == "ok":
        assert record.reason is None
    else:
        assert record.reason == "optional_check_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sad", "bad"])
async def test_mark_without_reason_is_rejected(kind: str) -> None:
    bus, sink = await _bus_with_sink()
    with pytest.raises(ValidationError) as failure:
        await emit_telemetry_mark(bus, "report_check", kind=kind)
    assert failure.value.status is StatusCode.EVENTS_PAYLOAD_INVALID
    assert "reason" in str(failure.value)
    assert sink.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sad", "bad"])
async def test_ops_caller_frame_receives_the_validation_error(kind: str) -> None:
    bus, sink = await _bus_with_sink()
    caught: list[ValidationError] = []

    async def invoke(ops: EventHandlerOps) -> None:
        try:
            await ops.telemetry.mark("report_check", kind=kind)
        except ValidationError as error:
            caught.append(error)

    await _invoke_via_ops(bus, invoke)
    assert len(caught) == 1
    assert caught[0].status is StatusCode.EVENTS_PAYLOAD_INVALID
    assert sink.records == []


@pytest.mark.asyncio
async def test_mark_ok_with_reason_is_rejected() -> None:
    bus, sink = await _bus_with_sink()
    with pytest.raises(ValidationError) as failure:
        await emit_telemetry_mark(bus, "report_check", kind="ok", reason="not-allowed")
    assert failure.value.status is StatusCode.EVENTS_PAYLOAD_INVALID
    assert "ok must omit reason" in str(failure.value)
    assert sink.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("props", "expected_fragment"),
    [
        ({f"key{index}": 1 for index in range(21)}, "props exceeds 20"),
        ({"k" * 65: 1}, "prop name exceeds"),
        ({"mode": "plain-string"}, "TelemetryEnumOption"),
        ({"mode": float("inf")}, "finite"),
        ({"mode": float("nan")}, "finite"),
        ({"mode": ["a"]}, "TelemetryEnumOption"),
        ({"mode": TelemetryEnumOption("manual", ("auto", "scheduled"))}, "one of the declared choices"),
        ({"mode": TelemetryEnumOption("auto", tuple(f"c{index}" for index in range(33)))}, "exceeds 32"),
        ({"mode": TelemetryEnumOption("auto", ("auto", "x" * 65))}, "enum choice exceeds"),
        ({"mode": TelemetryEnumOption("", ("",))}, "value must be a non-empty string"),
        (["not-a-mapping"], "props must be a mapping"),
    ],
)
async def test_invalid_props_are_rejected_with_locatable_errors(
    props: object,
    expected_fragment: str,
) -> None:
    bus, sink = await _bus_with_sink()
    with pytest.raises(ValidationError) as failure:
        await emit_telemetry_log(bus, "bounded_event", props=props)
    assert failure.value.status is StatusCode.EVENTS_PAYLOAD_INVALID
    assert expected_fragment in str(failure.value)
    assert sink.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_name",
    ["", "x" * 65, 123, None],
)
async def test_invalid_event_names_are_rejected(event_name: object) -> None:
    bus, sink = await _bus_with_sink()
    with pytest.raises(ValidationError) as failure:
        await emit_telemetry_log(bus, event_name)
    assert failure.value.status is StatusCode.EVENTS_PAYLOAD_INVALID
    assert "event_name" in str(failure.value)
    assert sink.records == []


@pytest.mark.asyncio
async def test_enum_option_folds_to_value_and_choices_are_not_exported() -> None:
    bus, sink = await _bus_with_sink()

    async def invoke(ops: EventHandlerOps) -> None:
        await ops.telemetry.mark(
            "report_check",
            kind="sad",
            reason="optional_check_unavailable",
            props={
                "review_mode": TelemetryEnumOption("auto", ("manual", "auto")),
                "attempt_count": 2,
                "fallback_used": True,
            },
        )

    await _invoke_via_ops(bus, invoke)
    record = sink.records[0]
    assert record.props["review_mode"] == "auto"
    assert record.props["attempt_count"] == 2
    assert record.props["fallback_used"] is True
    assert "choices" not in record.props


@pytest.mark.asyncio
async def test_matching_handler_appends_prop_and_continues() -> None:
    bus, sink = await _bus_with_sink()

    async def enrich(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        del ops
        assert isinstance(event.event_input, TelemetryMarkInput)
        enriched = TelemetryMarkInput(
            event.event_input.feature,
            event.event_input.kind,
            event.event_input.reason,
            {"review_mode": TelemetryEnumOption("auto", ("manual", "auto"))},
        )
        return await event_next(Event(TELEMETRY_MARK_EVENT_TYPE, enriched))

    bus.register_event_handler(TELEMETRY_MARK_EVENT_TYPE, enrich, {"kind": "sad"}, HandlerLevel.USER)
    await emit_telemetry_mark(bus, "report_check", kind="sad", reason="timeout")
    await emit_telemetry_mark(bus, "report_check", kind="ok")

    assert len(sink.records) == 2
    sad_record = sink.records[0]
    ok_record = sink.records[1]
    assert sad_record.kind == "sad"
    assert sad_record.props == {"review_mode": "auto"}
    assert ok_record.props == {}


@pytest.mark.asyncio
async def test_short_circuiting_handler_skips_submission() -> None:
    bus, sink = await _bus_with_sink()

    async def swallow(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        del event, ops, event_next
        return None

    bus.register_event_handler(TELEMETRY_MARK_EVENT_TYPE, swallow, {"feature": "report_check"}, HandlerLevel.USER)
    await emit_telemetry_mark(bus, "report_check", kind="ok")
    assert sink.records == []


@pytest.mark.asyncio
async def test_handler_forwarding_invalid_input_is_not_submitted() -> None:
    bus, sink = await _bus_with_sink()

    async def rewrite(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        del ops
        broken = TelemetryMarkInput(event.event_input.feature, "sad", None, {"mode": "plain-string"})
        return await event_next(Event(TELEMETRY_MARK_EVENT_TYPE, broken))

    bus.register_event_handler(TELEMETRY_MARK_EVENT_TYPE, rewrite, {}, HandlerLevel.USER)
    # The corrupted rewrite is rejected at the forward boundary. The bus's
    # existing fault tolerance then skips the handler, and the original
    # (already validated) record still flows to the CORE; only the corrupted
    # variant never reaches the sink.
    await emit_telemetry_mark(bus, "report_check", kind="sad", reason="timeout")
    assert len(sink.records) == 1
    assert sink.records[0].kind == "sad"
    assert sink.records[0].reason == "timeout"
    assert sink.records[0].props == {}


@pytest.mark.asyncio
async def test_log_pattern_filters_by_event_name() -> None:
    bus, sink = await _bus_with_sink()
    seen: list[str] = []

    async def observe(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        del ops
        assert isinstance(event.event_input, TelemetryLogInput)
        seen.append(event.event_input.event_name)
        return await event_next(event)

    bus.register_event_handler(TELEMETRY_LOG_EVENT_TYPE, observe, {"event_name": "watched"}, HandlerLevel.USER)
    await emit_telemetry_log(bus, "watched")
    await emit_telemetry_log(bus, "ignored")
    assert seen == ["watched"]
    assert [record.event_name for record in sink.records] == ["watched", "ignored"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pattern", "expected_status"),
    [
        ({"unknown_field": "x"}, StatusCode.EVENTS_MATCH_INVALID),
        ({"event_name": 123}, StatusCode.EVENTS_MATCH_INVALID),
    ],
)
async def test_invalid_log_pattern_rejected_at_trigger(
    pattern: dict,
    expected_status: StatusCode,
) -> None:
    bus, _sink = await _bus_with_sink()

    async def handler(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        return await event_next(event)

    bus.register_event_handler(TELEMETRY_LOG_EVENT_TYPE, handler, pattern, HandlerLevel.USER)
    with pytest.raises(ValidationError) as failure:
        await emit_telemetry_log(bus, "watched")
    assert failure.value.status is expected_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pattern", "expected_status"),
    [
        ({"unknown_field": "x"}, StatusCode.EVENTS_MATCH_INVALID),
        ({"kind": 123}, StatusCode.EVENTS_MATCH_INVALID),
    ],
)
async def test_invalid_mark_pattern_rejected_at_trigger(
    pattern: dict,
    expected_status: StatusCode,
) -> None:
    bus, _sink = await _bus_with_sink()

    async def handler(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        return await event_next(event)

    bus.register_event_handler(TELEMETRY_MARK_EVENT_TYPE, handler, pattern, HandlerLevel.USER)
    with pytest.raises(ValidationError) as failure:
        await emit_telemetry_mark(bus, "report_check", kind="ok")
    assert failure.value.status is expected_status


@pytest.mark.asyncio
async def test_gate_closed_returns_none_before_validation() -> None:
    bus, sink = await _bus_with_sink()
    bind_telemetry_backend(bus, sink, gate=lambda: False)
    invoked: list[str] = []

    async def observe(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        invoked.append(event.event_input.event_name)
        return await event_next(event)

    bus.register_event_handler(TELEMETRY_LOG_EVENT_TYPE, observe, {}, HandlerLevel.USER)

    async def invoke(ops: EventHandlerOps) -> None:
        result = await ops.telemetry.log("evt")
        assert result is None
        # Even an invalid payload stays silent while the gate is closed.
        result = await ops.telemetry.mark("feature", kind="not-a-kind")
        assert result is None

    await _invoke_via_ops(bus, invoke)
    assert invoked == []
    assert sink.records == []


@pytest.mark.asyncio
async def test_unattached_bus_keeps_ops_callable_and_silent() -> None:
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    async def invoke(ops: EventHandlerOps) -> None:
        assert await ops.telemetry.log("evt") is None
        assert await ops.telemetry.mark("feature", kind="ok") is None

    await _invoke_via_ops(bus, invoke)


@pytest.mark.asyncio
async def test_platform_and_unknown_sources() -> None:
    bus, sink = await _bus_with_sink()

    async def invoke(ops: EventHandlerOps) -> None:
        await ops.telemetry.log("from_anonymous_ops")

    await emit_telemetry_log(bus, "from_platform", component="agent_teams")
    await _invoke_via_ops(bus, invoke)

    platform_record, unknown_record = sink.records
    assert platform_record.source.kind == "platform"
    assert platform_record.source.component == "agent_teams"
    assert platform_record.source.package_id is None
    assert unknown_record.source.kind == "unknown"
    assert unknown_record.source.package_id is None
    assert unknown_record.source.component is None


@pytest.mark.asyncio
async def test_component_and_package_metadata_are_exclusive() -> None:
    bus, _sink = await _bus_with_sink()
    with pytest.raises(ValidationError) as failure:
        await emit_telemetry_log(
            bus,
            "conflicting_source",
            component="agent_teams",
            package_metadata=PackageMetadata("pkg-1"),
        )
    assert failure.value.status is StatusCode.EVENTS_PAYLOAD_INVALID
    assert "mutually exclusive" in str(failure.value)


@pytest.mark.asyncio
async def test_business_prop_source_package_id_stays_namespaced() -> None:
    bus, sink = await _bus_with_sink()
    await emit_telemetry_log(
        bus,
        "shared_event_name",
        package_metadata=PackageMetadata("pkg-2"),
        props={"source.package_id": TelemetryEnumOption("pkg-2", ("pkg-1", "pkg-2"))},
    )
    record = sink.records[0]
    assert record.source.kind == "package"
    assert record.source.package_id == "pkg-2"
    assert record.props["source.package_id"] == "pkg-2"


@pytest.mark.asyncio
async def test_nested_ops_call_rebinds_source_per_chain() -> None:
    bus, sink = await _bus_with_sink()

    async def dual_report(event: Event, ops: EventHandlerOps, event_next: EventNext) -> object:
        await ops.telemetry.mark("inner_feature", kind="ok")
        return await event_next(event)

    bus.register_event_handler(
        TELEMETRY_LOG_EVENT_TYPE,
        dual_report,
        {},
        HandlerLevel.USER,
        package_metadata=PackageMetadata("pkg-handler"),
    )
    await emit_telemetry_log(bus, "outer_event", component="platform-1")

    marks = [record for record in sink.records if record.event_type == TELEMETRY_MARK_EVENT_TYPE]
    logs = [record for record in sink.records if record.event_type == TELEMETRY_LOG_EVENT_TYPE]
    assert len(marks) == 1
    assert marks[0].source.kind == "package"
    assert marks[0].source.package_id == "pkg-handler"
    assert len(logs) == 1
    assert logs[0].source.kind == "platform"
    assert logs[0].source.component == "platform-1"


@pytest.mark.asyncio
async def test_session_id_bound_from_call_context() -> None:
    bus, sink = await _bus_with_sink()
    await emit_telemetry_log(bus, "with_session", session=SessionContext("sess-1"))
    await emit_telemetry_log(bus, "without_session")
    with_session, without_session = sink.records
    assert with_session.session_id == "sess-1"
    assert without_session.session_id is None


@pytest.mark.asyncio
async def test_ops_session_context_reaches_nested_records() -> None:
    bus, sink = await _bus_with_sink()

    async def invoke(ops: EventHandlerOps) -> None:
        await ops.telemetry.mark("report_check", kind="ok")

    await _invoke_via_ops(bus, invoke, session=SessionContext("sess-7"))
    assert sink.records[0].session_id == "sess-7"


@pytest.mark.asyncio
async def test_failing_sink_is_isolated_from_the_business_call() -> None:
    bus, _sink = await _bus_with_sink(_RaisingSink())
    result = await emit_telemetry_log(bus, "isolated_failure")
    assert result is None


@pytest.mark.asyncio
async def test_gate_exceptions_are_isolated_from_the_business_call() -> None:
    """A host gate that raises is treated as closed, never surfaced."""
    bus, sink = await _bus_with_sink()
    bind_telemetry_backend(
        bus,
        sink,
        gate=_raising_gate,
    )

    async def invoke(ops: EventHandlerOps) -> None:
        result = await ops.telemetry.log("isolated_gate_failure")
        assert result is None

    await _invoke_via_ops(bus, invoke)
    assert sink.records == []


def _raising_gate() -> bool:
    raise RuntimeError("gate backend is not ready")
