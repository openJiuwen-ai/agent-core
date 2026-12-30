# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Process-wide lifecycle facade for shared observability primitives."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.sdk.trace.export import SpanExporter

from openjiuwen.core.events.telemetry import (
    TelemetryRecord,
    bind_telemetry_backend,
)
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.runtime import ObservabilityRuntime

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus

_runtime = ObservabilityRuntime()


class _SharedTelemetrySink:
    """Resolve the live logs backend from the shared runtime per submission."""

    async def submit(self, record: TelemetryRecord) -> None:
        backend = _runtime.get_telemetry_logs_backend()
        if backend is None:
            return None
        await backend.submit(record)


def _telemetry_logs_gate() -> bool:
    """Return whether both observability switches enable the logs signal."""
    config = _runtime.get_config()
    if config is None or not config.enabled:
        return False
    return config.telemetry_logs.enabled


def attach_telemetry_to_bus(bus: ExtensionEventBus) -> None:
    """Bind the shared telemetry logs sink and gate to one extension bus.

    Call during host initialization, before ``ops.build`` runs on the bus
    (``Registry.init`` is the natural place). The gate reads the shared
    observability config on every call: with the logs signal off — or the
    runtime uninitialized — ``ops.telemetry.log`` / ``ops.telemetry.mark``
    stay callable and return ``None`` without validating or triggering.
    """
    bind_telemetry_backend(bus, _SharedTelemetrySink(), gate=_telemetry_logs_gate)


def init_observability(
    config: ObservabilityConfig,
    *,
    span_exporter_override: SpanExporter | None = None,
    additional_span_processors: Sequence[SpanProcessor] = (),
) -> None:
    """Initialize the shared runtime or attach additional processors."""

    _runtime.initialize(
        config,
        span_exporter_override=span_exporter_override,
        additional_span_processors=additional_span_processors,
    )


def shutdown_observability() -> None:
    """Shut down the shared runtime."""

    _runtime.shutdown()


def force_flush_provider(timeout_millis: int = 5000) -> None:
    """Force flush the shared runtime."""

    _runtime.force_flush(timeout_millis)


def get_tracer(name: str) -> Any:
    """Return a tracer bound to the shared runtime."""

    return _runtime.get_tracer(name)


def get_config() -> ObservabilityConfig | None:
    """Return the active observability configuration."""

    return _runtime.get_config()


def is_initialized() -> bool:
    """Return whether the shared runtime is initialized."""

    return _runtime.is_initialized()


def get_observability_runtime() -> ObservabilityRuntime:
    """Return the shared runtime for integration-specific lifecycle coordination."""

    return _runtime


__all__ = [
    "attach_telemetry_to_bus",
    "force_flush_provider",
    "get_config",
    "get_observability_runtime",
    "get_tracer",
    "init_observability",
    "is_initialized",
    "shutdown_observability",
]
