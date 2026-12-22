# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Telemetry record backend: an OTel Logs pipeline behind the bus CORE sink.

:class:`TelemetryLogsBackend` owns one ``LoggerProvider`` with a
:class:`~opentelemetry.sdk._logs.export.BatchLogRecordProcessor`, so a
submission only enqueues locally and remote delivery happens on the
processor's worker thread. Records are mapped to structured OTel log
records: ``log`` carries ``event_name``, ``mark`` carries ``feature`` /
``kind`` / ``reason``, and both carry ``props.<key>``, ``source.*`` and
``session.id`` attributes plus the active Span's trace context.

The ``file`` exporter appends one JSON line per record to a per-day
``telemetry-<YYYY-MM-DD>.jsonl`` file; the JSON keys are exactly the OTel
attribute names, so a file reader and an OTLP backend see the same fields.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from opentelemetry._logs import LogRecord, SeverityNumber
from opentelemetry.sdk._logs import LoggerProvider, ReadableLogRecord
from opentelemetry.sdk._logs.export import (
    BatchLogRecordProcessor,
    ConsoleLogRecordExporter,
    LogRecordExporter,
    LogRecordExportResult,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.trace import get_current_span

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.events.telemetry import (
    TELEMETRY_LOG_EVENT_TYPE,
    TelemetryRecord,
)
from openjiuwen.extensions.observability.config import TelemetryLogsConfig

if TYPE_CHECKING:
    from opentelemetry.trace import TraceFlags

_TELEMETRY_LOGGER_NAME = "openjiuwen.telemetry"

# LogRecord attribute keys. The file exporter writes the same names.
ATTR_EVENT_NAME = "event_name"
ATTR_FEATURE = "feature"
ATTR_KIND = "kind"
ATTR_REASON = "reason"
ATTR_PROPS_PREFIX = "props."
ATTR_SOURCE_KIND = "source.kind"
ATTR_SOURCE_PACKAGE_ID = "source.package_id"
ATTR_SOURCE_COMPONENT = "source.component"
ATTR_SESSION_ID = "session.id"

_KIND_SEVERITY: dict[str, SeverityNumber] = {
    "ok": SeverityNumber.INFO,
    "sad": SeverityNumber.WARN,
    "bad": SeverityNumber.ERROR,
}

_SEVERITY_TEXT: dict[SeverityNumber, str] = {
    SeverityNumber.INFO: "INFO",
    SeverityNumber.WARN: "WARN",
    SeverityNumber.ERROR: "ERROR",
}

# Cleanup runs at most every N export cycles to keep latency low.
_CLEANUP_INTERVAL = 64
_SECONDS_PER_DAY = 86400

# This exporter owns exactly one file shape: telemetry-YYYY-MM-DD.jsonl.
_TELEMETRY_DAY_FILE = re.compile(r"^telemetry-\d{4}-\d{2}-\d{2}\.jsonl$")


def _is_telemetry_day_file(entry: str) -> bool:
    """Return whether ``entry`` is a day file this exporter owns."""
    return _TELEMETRY_DAY_FILE.fullmatch(entry) is not None


def _active_span_context() -> tuple[int | None, int | None, "TraceFlags | None"]:
    """Return the valid active Span's trace context, or all-None."""
    span_context = get_current_span().get_span_context()
    if not span_context.is_valid:
        return (None, None, None)
    return (span_context.trace_id, span_context.span_id, span_context.trace_flags)


class TelemetryLogsBackend:
    """Map normalized telemetry records to OTel log records and emit them."""

    def __init__(
        self,
        config: TelemetryLogsConfig,
        *,
        service_name: str,
        log_record_exporter: LogRecordExporter | None = None,
    ) -> None:
        """Create the LoggerProvider and the exporter-selected processor.

        ``log_record_exporter`` bypasses the config-selected exporter, mirroring
        ``init_observability``'s ``span_exporter_override`` for tests and
        integration-specific coordination.
        """
        self._provider = LoggerProvider(resource=Resource.create({"service.name": service_name}))
        exporter = log_record_exporter if log_record_exporter is not None else build_telemetry_logs_exporter(config)
        if config.exporter == "console":
            # The console channel is a synchronous local-debug path: a record
            # becomes visible the moment it is submitted. It writes to stderr
            # (the diagnostics stream) - stdout stays reserved for program
            # output so pipe consumers are never interleaved with telemetry.
            from opentelemetry.sdk._logs.export import SimpleLogRecordProcessor

            self._provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
        else:
            self._provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        self._logger = self._provider.get_logger(_TELEMETRY_LOGGER_NAME)

    async def submit(self, record: TelemetryRecord) -> None:
        """Emit one log record; the batch processor enqueues it locally."""
        self._logger.emit(_to_log_record(record))

    def force_flush(self, timeout_millis: int = 5000) -> None:
        """Flush the batch processor within the given timeout."""
        try:
            self._provider.force_flush(timeout_millis=timeout_millis)
        except Exception as error:
            logger.warning("telemetry logs: force_flush failed - {}", error)

    def shutdown(self) -> None:
        """Flush on shutdown and release the provider."""
        try:
            self._provider.shutdown()
        except Exception as error:
            logger.warning("telemetry logs: shutdown failed - {}", error)

    def get_logger_provider(self) -> LoggerProvider:
        """Return the owned provider for integration-specific coordination."""
        return self._provider


def _to_log_record(record: TelemetryRecord) -> LogRecord:
    attributes: dict[str, object] = {}
    if record.event_type == TELEMETRY_LOG_EVENT_TYPE:
        body = record.event_name or ""
        attributes[ATTR_EVENT_NAME] = body
        severity = SeverityNumber.INFO
    else:
        body = record.feature or ""
        attributes[ATTR_FEATURE] = body
        kind = record.kind if record.kind in _KIND_SEVERITY else "ok"
        attributes[ATTR_KIND] = kind
        severity = _KIND_SEVERITY[kind]
        if record.reason is not None:
            attributes[ATTR_REASON] = record.reason
    for key, value in record.props.items():
        attributes[f"{ATTR_PROPS_PREFIX}{key}"] = value
    attributes[ATTR_SOURCE_KIND] = record.source.kind
    if record.source.package_id is not None:
        attributes[ATTR_SOURCE_PACKAGE_ID] = record.source.package_id
    if record.source.component is not None:
        attributes[ATTR_SOURCE_COMPONENT] = record.source.component
    if record.session_id is not None:
        attributes[ATTR_SESSION_ID] = record.session_id
    trace_id, span_id, trace_flags = _active_span_context()
    return LogRecord(
        timestamp=time.time_ns(),
        trace_id=trace_id,
        span_id=span_id,
        trace_flags=trace_flags,
        severity_text=_SEVERITY_TEXT.get(severity),
        severity_number=severity,
        body=body,
        attributes=attributes,
    )


def build_telemetry_logs_exporter(config: TelemetryLogsConfig) -> LogRecordExporter:
    """Construct the log record exporter selected by the configuration."""
    resolved = config.exporter
    if resolved == "otlp_grpc":
        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter

        return OTLPLogExporter(endpoint=config.endpoint, insecure=True)
    if resolved == "otlp_http":
        from opentelemetry.exporter.otlp.proto.http._log_exporter import (
            OTLPLogExporter as HttpLogExporter,
        )

        return HttpLogExporter(endpoint=config.endpoint)
    if resolved == "file":
        return TelemetryLogFileExporter(
            root_dir=config.logs_dir,
            retention_days=config.file_retention_days,
        )
    if resolved == "console":
        import sys

        return ConsoleLogRecordExporter(out=sys.stderr)
    raise build_error(
        StatusCode.PARAM_INVALID_ERROR,
        msg=f"unsupported telemetry logs exporter: {resolved}",
    )


class TelemetryLogFileExporter(LogRecordExporter):
    """Append one JSON line per record to ``<root_dir>/telemetry-<YYYY-MM-DD>.jsonl``.

    One append-only file per calendar day; both record types share it. Each
    line is a standalone JSON object whose keys are the OTel attribute names
    (``event_name`` or ``feature`` / ``kind`` / ``reason``, ``props.<key>``,
    ``source.*``, ``session.id``) plus ``timestamp``, ``severity``,
    ``trace_id`` and ``span_id``. Pair with ``BatchLogRecordProcessor`` so
    record submission does not block the business thread. Log files whose
    mtime predates ``retention_days`` are lazily pruned; cleanup never raises.
    """

    def __init__(self, root_dir: str = "./telemetry-logs", retention_days: int = 7) -> None:
        self.root_dir = root_dir
        self.retention_days = max(0, int(retention_days))
        # Serialize appends: the batch processor may call export() from its
        # worker thread while shutdown runs on the main thread.
        self._lock = threading.Lock()
        self._write_count = 0
        try:
            os.makedirs(self.root_dir, exist_ok=True)
        except Exception as exc:
            logger.warning("telemetry file exporter: cannot create logs_dir={} - {}", self.root_dir, exc)

    def export(self, batch: Sequence[ReadableLogRecord]) -> LogRecordExportResult:
        """Append every log record (one JSON line each) to today's file.

        The file is opened lazily after the first encodable line: an empty
        batch neither creates a stub file nor refreshes the day file's mtime.
        Called asynchronously by the batch processor.
        """
        file_path = os.path.join(self.root_dir, f"telemetry-{time.strftime('%Y-%m-%d')}.jsonl")
        try:
            with self._lock:
                handle = None
                try:
                    for log_record in batch or ():
                        try:
                            line = _encode_log_record_line(log_record)
                        except Exception as exc:
                            logger.warning("telemetry file exporter: encode failed - {}", exc)
                            continue
                        if handle is None:
                            handle = open(file_path, "a", encoding="utf-8")
                        handle.write(line)
                        handle.write("\n")
                finally:
                    if handle is not None:
                        handle.close()
        except OSError as exc:
            logger.warning("telemetry file exporter: append failed to {} - {}", file_path, exc)
        self._maybe_cleanup()
        return LogRecordExportResult.SUCCESS

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """No-op: export() writes straight to disk, nothing buffered to flush."""
        return True

    def shutdown(self) -> None:
        """No-op: nothing buffered; the last export() already hit disk."""
        return

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _maybe_cleanup(self) -> None:
        self._write_count += 1
        if self._write_count % _CLEANUP_INTERVAL != 0:
            return
        try:
            self._cleanup_old_files()
        except Exception as exc:
            logger.warning("telemetry file exporter: cleanup failed - {}", exc)

    def _cleanup_old_files(self) -> None:
        """Delete this exporter's day files whose mtime predates the cutoff.

        Only ``telemetry-YYYY-MM-DD.jsonl`` files this exporter owns are
        considered: ``logs_dir`` is user-configurable and may point at a
        directory shared with other components, so an unrelated ``*.jsonl``
        (another subsystem's log, an archive, a session export) is never
        touched, expired or not.
        ``FileNotFoundError`` is silently ignored in both the listdir and
        per-file steps (the dir may not exist yet; a file may have been
        removed by another process between listdir and stat/remove). Any
        other OSError is logged once and skipped so a single bad file
        can't abort the whole sweep.
        """
        if self.retention_days <= 0:
            return
        try:
            entries = os.listdir(self.root_dir)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning("telemetry file exporter: cannot list {} - {}", self.root_dir, exc)
            return

        cutoff = time.time() - self.retention_days * _SECONDS_PER_DAY
        for entry in entries:
            if not _is_telemetry_day_file(entry):
                continue
            file_path = os.path.join(self.root_dir, entry)
            if not os.path.isfile(file_path):
                continue
            try:
                if os.path.getmtime(file_path) < cutoff:
                    os.remove(file_path)
            except FileNotFoundError:
                # removed by another process between listdir and now
                continue
            except OSError as exc:
                logger.warning("telemetry file exporter: cannot prune {} - {}", file_path, exc)


def _encode_log_record_line(log_record: ReadableLogRecord) -> str:
    """Encode one readable log record as a single JSON line.

    The attribute keys are the design's field names, so the file line and
    the OTLP attributes carry the same vocabulary.
    """
    inner = log_record.log_record
    entry: dict[str, object] = dict(inner.attributes or {})
    entry["timestamp"] = _iso_timestamp(inner.timestamp)
    if inner.severity_text:
        entry["severity"] = inner.severity_text
    if inner.trace_id:
        entry["trace_id"] = format(inner.trace_id, "032x")
    if inner.span_id:
        entry["span_id"] = format(inner.span_id, "016x")
    return json.dumps(entry, ensure_ascii=False, default=str)


def _iso_timestamp(timestamp_ns: int | None) -> str:
    """Render a nanosecond timestamp as an ISO-8601 UTC string."""
    if not timestamp_ns:
        return ""
    seconds = timestamp_ns / 1_000_000_000
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
