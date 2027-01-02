# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Behavior tests for the telemetry logs backend, exporters and gate wiring."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from opentelemetry._logs import SeverityNumber
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.trace import TracerProvider

from openjiuwen.core.events import (
    Event,
    OPS_BUILD_EVENT_TYPE,
    ExtensionEventBus,
    TelemetryEnumOption,
    emit_telemetry_log,
    emit_telemetry_mark,
)
from openjiuwen.core.events.telemetry import TelemetryCallSource, TelemetryRecord
from openjiuwen.core.events.types import SessionContext
from openjiuwen.extensions.observability.config import ObservabilityConfig, TelemetryLogsConfig
from openjiuwen.extensions.observability.setup import (
    attach_telemetry_to_bus,
    init_observability,
    shutdown_observability,
)
from openjiuwen.extensions.observability.telemetry_logs import TelemetryLogsBackend


def _file_config(logs_dir: str) -> TelemetryLogsConfig:
    return TelemetryLogsConfig(
        enabled=True,
        exporter="file",
        logs_dir=logs_dir,
    )


def _record_for_log() -> TelemetryRecord:
    return TelemetryRecord(
        event_type="telemetry.log",
        event_name="task_submitted_for_review",
        feature=None,
        kind=None,
        reason=None,
        props={"review_mode": "auto"},
        source=TelemetryCallSource("package", package_id="pkg-1"),
        session_id="sess-1",
    )


def _record_for_mark() -> TelemetryRecord:
    return TelemetryRecord(
        event_type="telemetry.mark",
        event_name=None,
        feature="report_check",
        kind="sad",
        reason="optional_check_unavailable",
        props={},
        source=TelemetryCallSource("platform", component="agent_teams"),
        session_id=None,
    )


def _read_lines(root_dir: Path) -> list[dict]:
    day_file = root_dir / f"telemetry-{time.strftime('%Y-%m-%d')}.jsonl"
    assert day_file.is_file()
    return [json.loads(line) for line in day_file.read_text(encoding="utf-8").splitlines()]


@pytest.mark.asyncio
async def test_file_exporter_writes_both_record_types_to_one_day_file(tmp_path: Path) -> None:
    backend = TelemetryLogsBackend(_file_config(str(tmp_path)), service_name="svc")
    await backend.submit(_record_for_log())
    await backend.submit(_record_for_mark())
    backend.force_flush()

    lines = _read_lines(tmp_path)
    assert len(lines) == 2
    log_line, mark_line = lines
    assert log_line["event_name"] == "task_submitted_for_review"
    assert log_line["props.review_mode"] == "auto"
    assert log_line["source.kind"] == "package"
    assert log_line["source.package_id"] == "pkg-1"
    assert log_line["session.id"] == "sess-1"
    assert log_line["severity"] == "INFO"
    assert "trace_id" not in log_line
    assert "span_id" not in log_line

    assert mark_line["feature"] == "report_check"
    assert mark_line["kind"] == "sad"
    assert mark_line["reason"] == "optional_check_unavailable"
    assert mark_line["source.kind"] == "platform"
    assert mark_line["source.component"] == "agent_teams"
    assert "session.id" not in mark_line
    assert mark_line["severity"] == "WARN"


@pytest.mark.asyncio
async def test_file_exporter_uses_custom_logs_dir(tmp_path: Path) -> None:
    logs_dir = tmp_path / "custom-logs"
    backend = TelemetryLogsBackend(
        TelemetryLogsConfig(enabled=True, exporter="file", logs_dir=str(logs_dir)),
        service_name="svc",
    )
    await backend.submit(_record_for_log())
    backend.shutdown()

    lines = _read_lines(logs_dir)
    assert len(lines) == 1
    assert lines[0]["event_name"] == "task_submitted_for_review"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ok", "sad", "bad"])
async def test_severity_maps_from_mark_kind(kind: str, tmp_path: Path) -> None:
    backend = TelemetryLogsBackend(_file_config(str(tmp_path)), service_name="svc")
    reason = None if kind == "ok" else "timeout"
    record = TelemetryRecord(
        "telemetry.mark",
        None,
        "feature_x",
        kind,
        reason,
        {},
        TelemetryCallSource("unknown"),
        None,
    )
    await backend.submit(record)
    backend.force_flush()

    expected = {"ok": "INFO", "sad": "WARN", "bad": "ERROR"}[kind]
    line = _read_lines(tmp_path)[0]
    assert line["severity"] == expected


@pytest.mark.asyncio
async def test_trace_context_attached_only_within_active_span(tmp_path: Path) -> None:
    backend = TelemetryLogsBackend(_file_config(str(tmp_path)), service_name="svc")
    tracer = TracerProvider().get_tracer("test-telemetry")

    with tracer.start_as_current_span("outer") as span:
        span_context = span.get_span_context()
        await backend.submit(_record_for_log())
        backend.force_flush()
        line = _read_lines(tmp_path)[0]
        assert line["trace_id"] == format(span_context.trace_id, "032x")
        assert line["span_id"] == format(span_context.span_id, "016x")

    # Outside any span the record is still submitted, without trace fields.
    await backend.submit(_record_for_log())
    backend.force_flush()
    line_without_span = _read_lines(tmp_path)[1]
    assert "trace_id" not in line_without_span
    assert "span_id" not in line_without_span


@pytest.mark.asyncio
async def test_in_memory_exporter_receives_otel_attributes() -> None:
    exporter = InMemoryLogRecordExporter()
    backend = TelemetryLogsBackend(
        _file_config("./unused"),
        service_name="svc",
        log_record_exporter=exporter,
    )

    await backend.submit(_record_for_log())
    await backend.submit(_record_for_mark())
    backend.force_flush()

    finished = exporter.get_finished_logs()
    assert len(finished) == 2
    log_inner = finished[0].log_record
    mark_inner = finished[1].log_record
    assert log_inner.attributes["event_name"] == "task_submitted_for_review"
    assert log_inner.attributes["props.review_mode"] == "auto"
    assert log_inner.attributes["source.kind"] == "package"
    assert log_inner.attributes["source.package_id"] == "pkg-1"
    assert log_inner.attributes["session.id"] == "sess-1"
    assert not log_inner.trace_id
    assert mark_inner.attributes["feature"] == "report_check"
    assert mark_inner.attributes["kind"] == "sad"
    assert mark_inner.attributes["reason"] == "optional_check_unavailable"
    assert mark_inner.severity_number == SeverityNumber.WARN
    backend.shutdown()


def test_otlp_http_exporter_branch_selects_http_exporter() -> None:
    """`exporter: otlp_http` constructs the OTel HTTP log exporter class."""
    from openjiuwen.extensions.observability.config import TelemetryLogsConfig as Config
    from openjiuwen.extensions.observability.telemetry_logs import build_telemetry_logs_exporter
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter as HttpLogExporter

    exporter = build_telemetry_logs_exporter(
        Config(enabled=True, exporter="otlp_http", endpoint="http://localhost:4318/v1/logs"),
    )
    assert isinstance(exporter, HttpLogExporter)
    exporter.shutdown()


@pytest.mark.asyncio
async def test_console_exporter_writes_to_stderr_synchronously() -> None:
    """`exporter: console` writes OTel JSON to stderr without batching."""
    import io
    import sys

    from openjiuwen.extensions.observability.config import TelemetryLogsConfig as Config

    captured = io.StringIO()
    with pytest.MonkeyPatch.context() as patches:
        patches.setattr(sys, "stderr", captured)
        backend = TelemetryLogsBackend(
            Config(enabled=True, exporter="console"),
            service_name="console-test",
        )
        await backend.submit(_record_for_mark())
    lines = captured.getvalue()
    assert "feature" in lines
    assert "report_check" in lines
    # Synchronous visibility: the record is on the stream already, before any
    # force_flush - that immediacy is the point of the console channel.
    assert "kind" in lines
    backend.shutdown()


def test_telemetry_logs_config_defaults() -> None:
    default = ObservabilityConfig()
    assert default.telemetry_logs.enabled is False
    assert default.telemetry_logs.exporter == "otlp_grpc"
    assert default.telemetry_logs.endpoint == "http://localhost:4317"
    assert default.telemetry_logs.logs_dir == "./telemetry-logs"
    assert default.telemetry_logs.file_retention_days == 7


def test_telemetry_logs_config_accepts_all_exporters() -> None:
    for exporter in ("otlp_grpc", "otlp_http", "file", "console"):
        config = TelemetryLogsConfig(enabled=True, exporter=exporter)
        assert config.exporter == exporter


@pytest.mark.asyncio
async def test_runtime_lifecycle_and_gate_matrix(tmp_path: Path) -> None:
    traces_config = ObservabilityConfig(
        enabled=True,
        exporter="file",
        traces_dir=str(tmp_path / "traces"),
        telemetry_logs=_file_config(str(tmp_path / "logs")),
    )
    bus = ExtensionEventBus()
    attach_telemetry_to_bus(bus)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    # Not initialized: the gate is closed and ops calls stay silent no-ops.
    assert await emit_telemetry_log(bus, "before_init") is None

    try:
        init_observability(traces_config)
        from openjiuwen.extensions.observability.setup import get_observability_runtime

        assert get_observability_runtime().get_telemetry_logs_backend() is not None

        await emit_telemetry_log(bus, "after_init", session=SessionContext("sess-1"))
        get_observability_runtime().get_telemetry_logs_backend().force_flush()
        lines = _read_lines(tmp_path / "logs")
        assert [line["event_name"] for line in lines] == ["after_init"]
        assert lines[0]["session.id"] == "sess-1"

        shutdown_observability()
        assert get_observability_runtime().get_telemetry_logs_backend() is None
        assert await emit_telemetry_log(bus, "after_shutdown") is None
        assert len(_read_lines(tmp_path / "logs")) == 1
    finally:
        shutdown_observability()


@pytest.mark.asyncio
async def test_disabled_switches_keep_gate_closed(tmp_path: Path) -> None:
    bus = ExtensionEventBus()
    attach_telemetry_to_bus(bus)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    try:
        # Master switch on, logs sub-switch off (the default).
        init_observability(
            ObservabilityConfig(
                enabled=True,
                exporter="file",
                traces_dir=str(tmp_path / "traces"),
            )
        )
        from openjiuwen.extensions.observability.setup import get_observability_runtime

        assert get_observability_runtime().get_telemetry_logs_backend() is None
        assert await emit_telemetry_mark(bus, "report_check", kind="ok") is None
        await emit_telemetry_mark(bus, "report_check", kind="sad", reason="timeout")
        assert not (tmp_path / "logs").exists()
    finally:
        shutdown_observability()


@pytest.mark.asyncio
async def test_second_tier_can_open_logs_after_first_init_without_logs(tmp_path: Path) -> None:
    first = ObservabilityConfig(
        enabled=True,
        exporter="file",
        traces_dir=str(tmp_path / "traces"),
    )
    try:
        init_observability(first)
        from openjiuwen.extensions.observability.setup import get_observability_runtime

        assert get_observability_runtime().get_telemetry_logs_backend() is None

        # A later tier initializes with the logs signal on: the trace
        # provider keeps the first initializer's exporter, but the logs
        # backend owns its own LoggerProvider and is created now.
        second = ObservabilityConfig(
            enabled=True,
            exporter="file",
            traces_dir=str(tmp_path / "traces"),
            telemetry_logs=_file_config(str(tmp_path / "logs")),
        )
        init_observability(second)
        assert get_observability_runtime().get_telemetry_logs_backend() is not None

        # The telemetry logs switches must follow the latest caller, otherwise
        # the gate keeps reading the first initializer's
        # ``telemetry_logs.enabled=False`` and never lets a record through...
        stored = get_observability_runtime().get_config()
        assert stored.telemetry_logs is second.telemetry_logs
        bus = ExtensionEventBus()
        attach_telemetry_to_bus(bus)
        await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
        await emit_telemetry_mark(bus, "report_check", kind="ok")
        get_observability_runtime().get_telemetry_logs_backend().force_flush()
        lines = _read_lines(tmp_path / "logs")
        assert [line.get("feature") for line in lines] == ["report_check"]
    finally:
        shutdown_observability()


@pytest.mark.asyncio
async def test_second_tier_init_keeps_first_tier_redaction_policy(tmp_path: Path) -> None:
    """A later init (with or without logs) never loosens redaction.

    The trace provider and the span-attribute readers (run_span / rail call
    ``get_config()`` per record) keep serving the first initializer's privacy
    policy; only the telemetry logs sub-config follows the latest caller.
    """
    first = ObservabilityConfig(
        enabled=True,
        exporter="file",
        traces_dir=str(tmp_path / "traces"),
        redact_prompts=True,
        redact_completions=True,
    )
    try:
        init_observability(first)
        from openjiuwen.extensions.observability.setup import get_observability_runtime

        # A later tier arrives with redaction off and the logs signal on.
        second = ObservabilityConfig(
            enabled=True,
            exporter="file",
            traces_dir=str(tmp_path / "traces"),
            redact_prompts=False,
            redact_completions=False,
            telemetry_logs=_file_config(str(tmp_path / "logs")),
        )
        init_observability(second)
        stored = get_observability_runtime().get_config()
        assert stored is not second, "the whole snapshot must not be replaced"
        assert stored.redact_prompts is True
        assert stored.redact_completions is True
        assert stored.telemetry_logs is second.telemetry_logs
    finally:
        shutdown_observability()


def test_file_exporter_prunes_expired_log_files(tmp_path: Path) -> None:
    """Retention cleanup: only this exporter's expired day files are pruned."""
    import os

    from openjiuwen.extensions.observability.telemetry_logs import TelemetryLogFileExporter

    exporter = TelemetryLogFileExporter(root_dir=str(tmp_path), retention_days=7)
    stale = tmp_path / "telemetry-2026-01-01.jsonl"
    fresh = tmp_path / "telemetry-2026-12-20.jsonl"
    stale.write_text("{}\n", encoding="utf-8")
    fresh.write_text("{}\n", encoding="utf-8")
    day_old = 8 * 86400
    os.utime(stale, (time.time() - day_old, time.time() - day_old))
    os.utime(fresh, (time.time(), time.time()))

    exporter._cleanup_old_files()

    assert not stale.exists()
    assert fresh.exists()


def test_file_exporter_never_touches_unrelated_files_in_shared_dir(tmp_path: Path) -> None:
    """Cleanup owns only ``telemetry-YYYY-MM-DD.jsonl``: a shared logs_dir
    keeps every other file — expired jsonl, other naming, subdirectories and
    symlinks — untouched."""
    import os

    from openjiuwen.extensions.observability.telemetry_logs import TelemetryLogFileExporter

    exporter = TelemetryLogFileExporter(root_dir=str(tmp_path), retention_days=7)
    day_old = 8 * 86400
    expired = time.time() - day_old

    # An expired jsonl another subsystem owns, plus near-miss names that must
    # not match the day-file pattern.
    foreign_jsonl = tmp_path / "app-2026-01-01.jsonl"
    foreign_jsonl.write_text("{}\n", encoding="utf-8")
    os.utime(foreign_jsonl, (expired, expired))
    plain_txt = tmp_path / "telemetry-2026-01-01.txt"
    plain_txt.write_text("x", encoding="utf-8")
    loose_shape = tmp_path / "telemetry-notes.jsonl"
    loose_shape.write_text("{}\n", encoding="utf-8")
    os.utime(loose_shape, (expired, expired))
    double_ext = tmp_path / "telemetry-2026-01-01.jsonl.bak"
    double_ext.write_text("x", encoding="utf-8")

    # A subdirectory and a symlink whose names look like day files.
    subdir = tmp_path / "telemetry-2026-01-02.jsonl"
    subdir.mkdir()
    os.utime(subdir, (expired, expired))
    link_target = tmp_path / "outside.txt"
    link_target.write_text("keep", encoding="utf-8")
    link = tmp_path / "telemetry-2026-01-03.jsonl"
    if os.symlink is not None:
        os.symlink(link_target, link)

    # The one expired telemetry day file we do own.
    own_stale = tmp_path / "telemetry-2026-01-01.jsonl"
    own_stale.write_text("{}\n", encoding="utf-8")
    os.utime(own_stale, (expired, expired))

    exporter._cleanup_old_files()

    assert not own_stale.exists()
    assert foreign_jsonl.exists()
    assert plain_txt.exists()
    assert loose_shape.exists()
    assert double_ext.exists()
    assert subdir.exists()
    assert link_target.exists()


def test_file_exporter_keeps_all_files_when_retention_disabled(tmp_path: Path) -> None:
    """``retention_days <= 0`` disables pruning entirely."""
    import os

    from openjiuwen.extensions.observability.telemetry_logs import TelemetryLogFileExporter

    exporter = TelemetryLogFileExporter(root_dir=str(tmp_path), retention_days=0)
    stale = tmp_path / "telemetry-2026-01-01.jsonl"
    stale.write_text("{}\n", encoding="utf-8")
    day_old = 8 * 86400
    os.utime(stale, (time.time() - day_old, time.time() - day_old))

    exporter._cleanup_old_files()

    assert stale.exists()


@pytest.mark.asyncio
async def test_shutdown_flushes_pending_telemetry_records(tmp_path: Path) -> None:
    try:
        init_observability(
            ObservabilityConfig(
                enabled=True,
                exporter="file",
                traces_dir=str(tmp_path / "traces"),
                telemetry_logs=_file_config(str(tmp_path / "logs")),
            )
        )
        bus = ExtensionEventBus()
        attach_telemetry_to_bus(bus)
        await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
        await emit_telemetry_mark(
            bus,
            "report_check",
            kind="ok",
            props={"attempt_count": 2, "fallback_used": True},
        )
        shutdown_observability()

        lines = _read_lines(tmp_path / "logs")
        assert len(lines) == 1
        assert lines[0]["feature"] == "report_check"
        assert lines[0]["kind"] == "ok"
        assert lines[0]["props.attempt_count"] == 2
        assert lines[0]["props.fallback_used"] is True
    finally:
        shutdown_observability()
