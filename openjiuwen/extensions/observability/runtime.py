# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""OpenTelemetry provider lifecycle shared by observability integrations."""

from __future__ import annotations

import base64
import threading
from collections.abc import Sequence
from contextlib import suppress
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanLimits, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

from openjiuwen.core.common.exception.codes import StatusCode as ErrStatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.runner.callback.events import AgentEvents, ContextEvents, LLMCallEvents, ToolCallEvents
from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.context_compression_handler import (
    ContextCompressionObservabilityBridge,
)
from openjiuwen.extensions.observability.demand import is_export_enabled
from openjiuwen.extensions.observability.exporters.langfuse import (
    LangfuseExporterConfig,
    build_langfuse_span_exporter,
    project_langfuse_span,
)
from openjiuwen.extensions.observability.exporters.transforming import (
    TransformingSpanExporter,
    materialize_span_references,
)
from openjiuwen.extensions.observability.file_exporter import TraceFileExporter
from openjiuwen.extensions.observability.instrumentation import (
    ensure_global_http_instrumentation,
    resolve_global_instrument_flag,
)
from openjiuwen.extensions.observability.semconv import OJ_TRAJECTORY_EVENT_KIND
from openjiuwen.extensions.observability.span_context import (
    ActiveSpanTracker,
    get_active_span_tracker,
    set_active_span_tracker,
)
from openjiuwen.extensions.observability.telemetry_logs import TelemetryLogsBackend


class SafeSpanProcessor(SpanProcessor):
    """Prevent an optional processor failure from breaking span export."""

    def __init__(self, processor: SpanProcessor) -> None:
        self._processor = processor
        self._shutdown_called = False

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        try:
            self._processor.on_start(span, parent_context=parent_context)
        except Exception as exc:
            self._log_failure("on_start", exc)

    def on_end(self, span: Any) -> None:
        try:
            self._processor.on_end(span)
        except Exception as exc:
            self._log_failure("on_end", exc)

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        try:
            result = self._processor.force_flush(timeout_millis)
        except Exception as exc:
            self._log_failure("force_flush", exc)
            return True
        if result is False:
            logger.warning(
                "otel: additional span processor {} force_flush returned False",
                type(self._processor).__name__,
            )
        return True

    def shutdown(self) -> None:
        if self._shutdown_called:
            return
        self._shutdown_called = True
        try:
            self._processor.shutdown()
        except Exception as exc:
            self._log_failure("shutdown", exc)

    def _log_failure(self, method: str, exc: Exception) -> None:
        # Logging is secondary to processor isolation and must not escape.
        with suppress(Exception):
            logger.warning(
                "otel: additional span processor {}.{} failed - {}",
                type(self._processor).__name__,
                method,
                exc,
            )


class _ExportGate(SpanProcessor):
    """Keep local window commits out of exporters and honor configured demand.

    A provider keeps the exporter it was created with (OTel allows no
    processor removal), so a runtime that needs the provider only for span
    capture — a trajectory store, or any capture-only consumer — must be able
    to silence the exporter without tearing the provider down. The gate
    consults the demand coordinator on every ended span; flush and shutdown
    always pass through so provider teardown is never blocked by a closed
    gate.
    """

    def __init__(self, inner: SpanProcessor, *, check_demand: bool = True) -> None:
        self._inner = inner
        self._check_demand = check_demand

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        self._inner.on_start(span, parent_context=parent_context)

    def on_end(self, span: Any) -> None:
        if (span.attributes or {}).get(OJ_TRAJECTORY_EVENT_KIND) == "context.window.commit":
            return
        try:
            if not self._check_demand or is_export_enabled():
                self._inner.on_end(span)
        except Exception as exc:
            # Fail open: a runtime that explicitly enabled observability must
            # not lose data to a gate bug. The fallback is guarded too — this
            # runs synchronously inside ``span.end``.
            logger.warning("otel: export gate failed open - {}", exc)
            try:
                self._inner.on_end(span)
            except Exception as inner_exc:
                logger.warning("otel: export gate fallback failed - {}", inner_exc)

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)

    def shutdown(self) -> None:
        self._inner.shutdown()


class ObservabilityRuntime:
    """Own one configured ``TracerProvider`` and its processor lifecycle.

    Also owns the telemetry Logs backend (an independent OTel
    ``LoggerProvider``) when the config enables the logs signal; see
    :mod:`openjiuwen.extensions.observability.telemetry_logs`.
    """

    def __init__(self) -> None:
        self._provider: TracerProvider | None = None
        self._config: ObservabilityConfig | None = None
        self._additional_processors: list[SpanProcessor] = []
        self._tracker: ActiveSpanTracker | None = None
        self._telemetry_logs: TelemetryLogsBackend | None = None
        self._callback_handler: OtelCallbackHandler | None = None
        self._context_compression_handler: ContextCompressionObservabilityBridge | None = None
        self._registered_callbacks: list[tuple[str, Any]] = []
        self._callback_framework: Any | None = None
        self._callback_namespace = "extensions.observability"
        self._lock = threading.RLock()
        self._initializing = False

    def initialize(
        self,
        config: ObservabilityConfig,
        *,
        span_exporter_override: SpanExporter | None = None,
        additional_span_processors: Sequence[SpanProcessor] = (),
    ) -> None:
        """Create the provider and register its exporter and processors."""
        with self._lock:
            if not config.enabled:
                logger.info("observability disabled by config")
                return
            if self._provider is not None:
                # JiuwenSwarm creates online rails through a no-arg plugin API,
                # so `agent_evolving.agent_rl.online.core.rail_factory` may
                # initialize this shared provider first. A later caller can
                # still supply an exporter override that must not be dropped;
                # resolve references for it exactly as the first-init path does.
                if span_exporter_override is not None:
                    self._provider.add_span_processor(
                        _ExportGate(
                            SimpleSpanProcessor(
                                TransformingSpanExporter(span_exporter_override, materialize_span_references)
                            ),
                            check_demand=False,
                        )
                    )
                self.add_span_processors(additional_span_processors)
                # The trace provider keeps the first initializer's exporter and
                # privacy settings; only the telemetry logs switches follow the
                # latest caller. The logs gate reads the stored config on every
                # submission, so a first-init without logs must not pin
                # ``telemetry_logs`` off when a later tier opens the signal —
                # but replacing the whole config would silently drop the first
                # initializer's redaction policy on the live span path
                # (run_span / rail read get_config() per record), so the update
                # is merged onto the stored snapshot, field by field, for the
                # logs sub-config only.
                if self._config is not None and self._config.telemetry_logs != config.telemetry_logs:
                    self._config = self._config.model_copy(
                        update={"telemetry_logs": config.telemetry_logs},
                    )
                if config.telemetry_logs.enabled and self._telemetry_logs is None:
                    # The logs backend owns its own LoggerProvider, so a later
                    # tier can still open the logs signal even though the trace
                    # provider keeps the first initializer's exporter.
                    self._telemetry_logs = TelemetryLogsBackend(
                        config.telemetry_logs,
                        service_name=config.service_name,
                    )
                return
            if self._initializing:
                raise RuntimeError("observability initialization is already in progress")

            self._initializing = True
            provider: TracerProvider | None = None
            additional_processors: list[SpanProcessor] = []
            telemetry_logs: TelemetryLogsBackend | None = None
            try:
                tracker = ActiveSpanTracker()
                provider = TracerProvider(
                    resource=Resource.create({"service.name": config.service_name}),
                    sampler=ParentBased(root=TraceIdRatioBased(config.sample_rate)),
                    span_limits=SpanLimits(max_attributes=config.max_attributes),
                )
                provider.add_span_processor(tracker)

                exporter = span_exporter_override or build_span_exporter(config)
                # The console exporter is wrapped in a materializing transform
                # (see build_span_exporter); see through the wrapper so console
                # output stays on the synchronous SimpleSpanProcessor path.
                unwrapped = getattr(exporter, "exporter", exporter)
                if span_exporter_override is not None:
                    # An injected exporter ships spans however its owner sees
                    # fit, including off-process, so references are resolved for
                    # it the same way the built-in exporters are (see
                    # build_span_exporter); it is an explicit intent to export
                    # and is independent of the configured export demand.
                    exporter = TransformingSpanExporter(exporter, materialize_span_references)
                    provider.add_span_processor(_ExportGate(SimpleSpanProcessor(exporter), check_demand=False))
                else:
                    # The config-built exporter goes through the export gate so
                    # capture-only consumers (for example a trajectory store)
                    # hold the provider up without exporting.
                    provider.add_span_processor(
                        _ExportGate(
                            SimpleSpanProcessor(exporter)
                            if isinstance(unwrapped, ConsoleSpanExporter)
                            else BatchSpanProcessor(exporter)
                        )
                    )

                self._register_span_processors(
                    provider,
                    additional_span_processors,
                    tracked_processors=additional_processors,
                )
                self._provider = provider
                self._config = config
                self._tracker = tracker
                set_active_span_tracker(tracker)
                self._additional_processors.extend(additional_processors)
                if config.telemetry_logs.enabled:
                    telemetry_logs = TelemetryLogsBackend(
                        config.telemetry_logs,
                        service_name=config.service_name,
                    )

                callback_handler = OtelCallbackHandler(
                    config,
                    tracer=provider.get_tracer("openjiuwen.extensions.observability"),
                )
                context_compression_handler = ContextCompressionObservabilityBridge(
                    tracer=provider.get_tracer("openjiuwen.extensions.observability.context"),
                    window_messages=callback_handler.context_window_messages,
                )
                self._callback_handler = callback_handler
                self._context_compression_handler = context_compression_handler
                self._register_callbacks(
                    self._callback_pairs(callback_handler, context_compression_handler)
                )
                try:
                    trace.set_tracer_provider(provider)
                except Exception as exc:
                    logger.warning("otel: set_tracer_provider failed - {}", exc)
                # HTTP instrumentation (traceparent propagation) must run after
                # the global provider is set: the instrumentors bind their
                # tracer to the process-global provider at instrument() time.
                if resolve_global_instrument_flag(config.global_instrument_enable):
                    ensure_global_http_instrumentation()
                self._telemetry_logs = telemetry_logs
            except Exception:
                self._unregister_callbacks()
                if telemetry_logs is not None:
                    with suppress(Exception):
                        telemetry_logs.shutdown()
                if provider is not None:
                    try:
                        provider.shutdown()
                    except Exception as exc:
                        logger.warning("otel: initialization rollback provider shutdown failed - {}", exc)
                self._provider = None
                self._config = None
                self._tracker = None
                self._telemetry_logs = None
                self._callback_handler = None
                self._context_compression_handler = None
                set_active_span_tracker(None)
                self._additional_processors.clear()
                raise
            finally:
                self._initializing = False

    def add_span_processors(self, processors: Sequence[SpanProcessor]) -> None:
        """Attach optional processors once, using object identity."""
        with self._lock:
            if self._provider is None:
                raise RuntimeError("observability is not initialized")
            self._register_span_processors(self._provider, processors)

    def get_tracer(self, name: str) -> Any:
        """Return a tracer bound to this runtime's provider."""
        with self._lock:
            if self._provider is not None:
                return self._provider.get_tracer(name)
            return trace.get_tracer(name)

    def get_config(self) -> ObservabilityConfig | None:
        """Return the active configuration, if initialized."""
        with self._lock:
            return self._config

    def get_telemetry_logs_backend(self) -> TelemetryLogsBackend | None:
        """Return the telemetry logs backend, if the logs signal is enabled."""
        with self._lock:
            return self._telemetry_logs

    def is_initialized(self) -> bool:
        """Return whether this runtime owns an active provider."""
        with self._lock:
            return self._provider is not None

    def force_flush(self, timeout_millis: int = 5000) -> None:
        """Flush all registered processors."""
        with self._lock:
            if self._provider is None:
                return
            try:
                self._provider.force_flush(timeout_millis=timeout_millis)
            except Exception as exc:
                logger.warning("otel: force_flush failed - {}", exc)
            if self._telemetry_logs is not None:
                self._telemetry_logs.force_flush(timeout_millis)

    def shutdown(self, timeout_millis: int = 5000) -> None:
        """Flush and shut down the provider, then clear runtime state."""
        with self._lock:
            provider = self._provider
            tracker = self._tracker
            telemetry_logs = self._telemetry_logs
            try:
                self._unregister_callbacks()
                if tracker is not None:
                    try:
                        tracker.flush_all_spans(exclude_root_span=False)
                    except Exception as exc:
                        logger.warning("otel: tracker flush failed - {}", exc)
                if provider is not None:
                    try:
                        provider.force_flush(timeout_millis=timeout_millis)
                    except Exception as exc:
                        logger.warning("otel: provider force_flush failed - {}", exc)
                    try:
                        provider.shutdown()
                    except Exception as exc:
                        logger.warning("otel: provider shutdown failed - {}", exc)
                if telemetry_logs is not None:
                    telemetry_logs.shutdown()
            finally:
                self._provider = None
                self._config = None
                self._tracker = None
                self._telemetry_logs = None
                self._callback_handler = None
                self._context_compression_handler = None
                if get_active_span_tracker() is tracker:
                    set_active_span_tracker(None)
                self._additional_processors.clear()

    def get_tracker(self) -> ActiveSpanTracker | None:
        """Return the tracker owned by this runtime, if initialized."""
        with self._lock:
            return self._tracker

    @staticmethod
    def _callback_pairs(
        handler: OtelCallbackHandler,
        context_compression_handler: ContextCompressionObservabilityBridge,
    ) -> list[tuple[str, Any]]:
        """Return the framework events handled by the common callback rail."""
        return [
            (LLMCallEvents.LLM_INVOKE_INPUT, handler.on_llm_invoke_input),
            (
                LLMCallEvents.LLM_INVOKE_INPUT,
                context_compression_handler.on_llm_request_input,
            ),
            (LLMCallEvents.LLM_STREAM_INPUT, handler.on_llm_stream_input),
            (
                LLMCallEvents.LLM_STREAM_INPUT,
                context_compression_handler.on_llm_request_input,
            ),
            (LLMCallEvents.LLM_INPUT, handler.on_llm_input),
            (LLMCallEvents.LLM_REQUEST_DISPATCHED, handler.on_llm_request_dispatched),
            (LLMCallEvents.LLM_REQUEST_COMPLETED, handler.on_llm_request_completed),
            (LLMCallEvents.LLM_RESPONSE_STARTED, handler.on_llm_response_started),
            (LLMCallEvents.LLM_ROUTE, handler.on_llm_route),
            (LLMCallEvents.LLM_ROUTE_ATTEMPT, handler.on_llm_route),
            (LLMCallEvents.LLM_STREAM_OUTPUT, handler.on_llm_stream_output),
            (LLMCallEvents.LLM_STREAM_COMPLETED, handler.on_llm_stream_completed),
            (LLMCallEvents.LLM_INVOKE_OUTPUT, handler.on_llm_invoke_output),
            (LLMCallEvents.LLM_OUTPUT, handler.on_llm_output),
            (LLMCallEvents.LLM_CALL_ERROR, handler.on_llm_call_error),
            (ToolCallEvents.TOOL_CALL_STARTED, handler.on_tool_call_started),
            (ToolCallEvents.TOOL_CALL_FINISHED, handler.on_tool_call_finished),
            (ToolCallEvents.TOOL_CALL_ERROR, handler.on_tool_call_error),
            (AgentEvents.AGENT_INVOKE_INPUT, handler.on_agent_invoke_input),
            (AgentEvents.AGENT_INVOKE_OUTPUT, handler.on_agent_invoke_output),
            (AgentEvents.AGENT_STREAM_INPUT, handler.on_agent_stream_input),
            (AgentEvents.AGENT_STREAM_OUTPUT, handler.on_agent_stream_output),
            (
                ContextEvents.CONTEXT_COMPRESSION_STATE,
                context_compression_handler.on_context_compression_state,
            ),
        ]

    def _register_callbacks(
        self,
        callbacks: Sequence[tuple[str, Any]],
    ) -> list[tuple[str, Any]]:
        """Register callback pairs and roll back a partial registration.

        A missing callback framework is a supported optional-runtime mode: a
        warning is emitted and the provider remains initialized.
        """
        with self._lock:
            target = self._resolve_callback_framework()
            if target is None:
                logger.warning("otel: callback framework unavailable; skipping callback registration")
                return []
            pairs: list[tuple[str, Any]] = []
            for event, callback in callbacks:
                is_registered = any(
                    registered_event == event and registered_callback is callback
                    for registered_event, registered_callback in self._registered_callbacks
                )
                if not is_registered:
                    pairs.append((event, callback))
            if not pairs:
                return []
            registered: list[tuple[str, Any]] = []
            try:
                for event, callback in pairs:
                    target.register_sync(
                        event,
                        callback,
                        namespace=self._callback_namespace,
                    )
                    registered.append((event, callback))
            except Exception:
                self._unregister_callback_pairs(target, registered)
                raise
            self._callback_framework = target
            self._registered_callbacks.extend(registered)
            return registered

    def _unregister_callbacks(self) -> None:
        """Unregister callbacks previously registered by this runtime."""
        with self._lock:
            framework = self._callback_framework
            registered = list(self._registered_callbacks)
            self._registered_callbacks.clear()
            self._callback_framework = None
            if framework is None:
                return
            self._unregister_callback_pairs(framework, registered)

    @staticmethod
    def _resolve_callback_framework() -> Any | None:
        try:
            from openjiuwen.core.runner import Runner

            return Runner.callback_framework
        except Exception as exc:
            logger.warning("otel: cannot reach callback framework - {}", exc)
            return None

    @staticmethod
    def _unregister_callback_pairs(framework: Any, registered: Sequence[tuple[str, Any]]) -> None:
        for event, callback in registered:
            try:
                framework.unregister_sync(event, callback)
            except Exception as exc:
                logger.warning("otel: failed to unregister {} - {}", event, exc)

    def _register_span_processors(
        self,
        provider: TracerProvider,
        processors: Sequence[SpanProcessor],
        *,
        tracked_processors: list[SpanProcessor] | None = None,
    ) -> None:
        registered = self._additional_processors if tracked_processors is None else tracked_processors
        for processor in processors:
            if any(existing is processor for existing in registered):
                continue
            provider.add_span_processor(SafeSpanProcessor(processor))
            registered.append(processor)


def build_span_exporter(config: ObservabilityConfig) -> SpanExporter:
    """Construct the exporter selected by the configuration.

    Exporters that ship spans off-process (console, OTLP gRPC/HTTP) are
    wrapped in a materializing transform: a restated attribute stated as a
    sequence reference names content held by this process, so it must be
    resolved before the span leaves. The file exporter resolves during its
    per-line encode and is left unwrapped, keeping its batch memory free
    of full-content copies.
    """
    resolved = config.exporter
    if resolved == "console":
        return TransformingSpanExporter(ConsoleSpanExporter(), materialize_span_references)
    if resolved == "file":
        # The file exporter is the file WAL for Langfuse ingestion: it is
        # wrapped in the same projection the ``langfuse`` exporter sends, so
        # its OTLP JSON lines match what Langfuse would receive.
        return wrap_langfuse_projection(
            TraceFileExporter(
                root_dir=config.traces_dir,
                retention_days=config.file_retention_days,
            ),
            LangfuseExporterConfig.from_observability_config(config),
        )
    if resolved == "langfuse":
        return build_langfuse_span_exporter(config)
    if resolved == "otlp_grpc":
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

        return TransformingSpanExporter(
            OTLPSpanExporter(
                endpoint=config.endpoint,
                insecure=True,
                headers=build_auth_headers(config),
            ),
            materialize_span_references,
        )
    if resolved == "otlp_http":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter as HttpExporter,
        )

        return TransformingSpanExporter(
            HttpExporter(endpoint=config.endpoint, headers=build_auth_headers(config)),
            materialize_span_references,
        )
    raise build_error(
        ErrStatusCode.PARAM_INVALID_ERROR,
        msg=f"unsupported observability exporter: {resolved}",
    )


def wrap_langfuse_projection(
    exporter: SpanExporter,
    langfuse_config: LangfuseExporterConfig,
) -> SpanExporter:
    """Wrap one exporter behind the shared Langfuse span projection."""
    return TransformingSpanExporter(
        exporter,
        transform=lambda span: project_langfuse_span(span, langfuse_config),
    )


def build_auth_headers(config: ObservabilityConfig) -> dict[str, str]:
    """Build Basic authentication headers for a configured OTLP backend."""
    if not config.langfuse_public_key or not config.langfuse_secret_key:
        return {}
    credentials = base64.b64encode(f"{config.langfuse_public_key}:{config.langfuse_secret_key}".encode()).decode()
    return {"authorization": f"Basic {credentials}"}


__all__ = [
    "ObservabilityRuntime",
    "SafeSpanProcessor",
    "build_auth_headers",
    "build_span_exporter",
]
