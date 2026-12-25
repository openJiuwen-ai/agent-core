# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import base64
import hashlib
import json

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openjiuwen.core.context_engine.context.processor_state_recorder import (
    ContextProcessorStateRecorder,
)
from openjiuwen.core.context_engine.schema.context_state import (
    ContextCompressionMetric,
    ContextCompressionSaved,
    ContextCompressionState,
)
from openjiuwen.core.foundation.llm import BaseMessage
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.runtime import ObservabilityRuntime
from openjiuwen.extensions.observability.semconv import (
    OJ_COMPACTION_CHUNK_INDEX,
    OJ_COMPACTION_CHUNK_TOTAL,
    OJ_COMPACTION_CONTENT_SHA256,
    OJ_COMPACTION_MESSAGE_COUNT,
    OJ_SESSION_ID,
    OJ_TRAJECTORY_PAYLOAD,
)
from openjiuwen.extensions.observability.span_context import reset_state
from openjiuwen.extensions.observability.trajectory_events import (
    COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV,
    COMPACTION_SNAPSHOT_EVENT_KIND,
    DEFAULT_COMPACTION_SNAPSHOT_CHUNK_SIZE,
    resolve_compaction_snapshot_chunk_size,
)


def _state(status: str) -> ContextCompressionState:
    return ContextCompressionState(
        operation_id="compression-operation-1",
        status=status,
        phase="get_context_window",
        processor="DialogueCompressor",
        model="model-1",
        before=ContextCompressionMetric(messages=12, tokens=1200),
        after=(
            ContextCompressionMetric(messages=4, tokens=300)
            if status == "completed"
            else None
        ),
        saved=(
            ContextCompressionSaved(messages=8, tokens=900, percent=75.0)
            if status == "completed"
            else None
        ),
        summary="compressed 12 messages into 4",
        compact_summary="durable compacted context",
    )


def _messages(count: int = 3, content_size: int = 0) -> list[BaseMessage]:
    return [
        BaseMessage(role="user", content=f"original message {index}{'x' * content_size}")
        for index in range(count)
    ]


def _setup_runtime() -> tuple[ObservabilityRuntime, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    runtime = ObservabilityRuntime()
    runtime.initialize(
        ObservabilityConfig(
            enabled=True,
            service_name="compaction-snapshot-test",
            sample_rate=1.0,
        ),
        span_exporter_override=exporter,
    )
    return runtime, exporter


def _snapshot_spans(exporter: InMemorySpanExporter) -> list:
    return [
        span
        for span in exporter.get_finished_spans()
        if span.name == COMPACTION_SNAPSHOT_EVENT_KIND
    ]


def _collect_chunk_attrs(span) -> dict[int, str]:
    parts: dict[int, str] = {}
    prefix = "openjiuwen.trajectory.chunk."
    for key, value in span.attributes.items():
        if not key.startswith(prefix):
            continue
        suffix = key[len(prefix) :]
        if not suffix.isdigit():
            continue
        parts[int(suffix)] = value
    return parts


def _reassemble(spans: list) -> tuple[str, dict]:
    parts: dict[int, str] = {}
    for span in spans:
        parts.update(_collect_chunk_attrs(span))
    joined = "".join(parts[index] for index in sorted(parts))
    return base64.b64decode(joined).decode("utf-8"), json.loads(
        spans[0].attributes[OJ_TRAJECTORY_PAYLOAD]
    )


@pytest.mark.asyncio
async def test_completed_state_forwards_pre_compaction_messages_as_chunk_spans() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    recorder = ContextProcessorStateRecorder(
        session_id="sub-session-1",
        context_id="context-1",
        get_session_ref=lambda: None,
    )
    messages = _messages(count=3)
    try:
        tracer = runtime.get_tracer("compaction-snapshot-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "root-session-1"}
        ):
            await recorder.emit(object(), _state("started"))
            await recorder.emit(
                object(), _state("completed"), pre_compaction_messages=messages
            )
        spans = _snapshot_spans(exporter)
        assert len(spans) == 1
        decoded, payload = _reassemble(spans)
        assert payload["snapshot_kind"] == "pre_compaction"
        assert payload["operation_id"] == "compression-operation-1"
        assert payload["processor"] == "DialogueCompressor"
        assert payload["phase"] == "get_context_window"
        assert payload["session_id"] == "sub-session-1"
        assert payload["context_id"] == "context-1"
        assert payload["message_count"] == 3
        assert payload["chunk_index_start"] == 0
        assert payload["chunk_index_end"] == 0
        assert payload["chunk_total"] == 1
        parsed = json.loads(decoded)
        assert [item["content"] for item in parsed] == [
            message.content for message in messages
        ]
        assert payload["content_sha256"] == hashlib.sha256(
            decoded.encode("utf-8")
        ).hexdigest()
        assert spans[0].attributes[OJ_COMPACTION_CHUNK_INDEX] == 0
        assert spans[0].attributes[OJ_COMPACTION_CHUNK_TOTAL] == 1
        assert spans[0].attributes[OJ_COMPACTION_MESSAGE_COUNT] == 3
        assert spans[0].attributes[OJ_COMPACTION_CONTENT_SHA256] == payload["content_sha256"]
    finally:
        runtime.shutdown()


@pytest.mark.asyncio
async def test_large_window_splits_into_size_capped_chunks_with_full_hash() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    recorder = ContextProcessorStateRecorder(
        session_id="sub-session-1",
        context_id="context-1",
        get_session_ref=lambda: None,
    )
    # ~240k chars of content forces 6144-char base64 chunks and multi-event
    # grouping (30 chunks per snapshot span).
    messages = _messages(count=3, content_size=80000)
    try:
        tracer = runtime.get_tracer("compaction-snapshot-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "root-session-1"}
        ):
            await recorder.emit(
                object(), _state("completed"), pre_compaction_messages=messages
            )
        spans = _snapshot_spans(exporter)
        chunk_total = spans[0].attributes[OJ_COMPACTION_CHUNK_TOTAL]
        assert chunk_total > 30
        expected_events = -(-chunk_total // 30)
        assert len(spans) == expected_events
        assert len(spans) < chunk_total
        decoded, payload = _reassemble(spans)
        assert payload["chunk_total"] == chunk_total
        assert payload["total_chars"] == len(decoded)
        assert payload["content_sha256"] == hashlib.sha256(
            decoded.encode("utf-8")
        ).hexdigest()
        parsed = json.loads(decoded)
        assert [item["content"] for item in parsed] == [
            message.content for message in messages
        ]
        # Grouped events: contiguous ranges, bounded attr count/size, and
        # per-chunk sha256 attributes for integrity.
        covered: set[int] = set()
        for span in spans:
            span_parts = _collect_chunk_attrs(span)
            assert len(span_parts) == span.attributes["openjiuwen.trajectory.chunk.count"]
            assert len(span.attributes) <= 128
            payload_item = json.loads(span.attributes[OJ_TRAJECTORY_PAYLOAD])
            assert "chunk_b64" not in payload_item
            for index, value in span_parts.items():
                assert len(value.encode("ascii")) <= 8192
                assert span.attributes[
                    f"openjiuwen.trajectory.chunk.{index}.sha256"
                ] == hashlib.sha256(value.encode("ascii")).hexdigest()
                covered.add(index)
        assert covered == set(range(chunk_total))
    finally:
        runtime.shutdown()


@pytest.mark.asyncio
async def test_non_completed_states_do_not_emit_snapshot() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    recorder = ContextProcessorStateRecorder(
        session_id="sub-session-1",
        context_id="context-1",
        get_session_ref=lambda: None,
    )
    try:
        tracer = runtime.get_tracer("compaction-snapshot-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "root-session-1"}
        ):
            await recorder.emit(
                object(), _state("started"), pre_compaction_messages=_messages()
            )
            await recorder.emit(
                object(), _state("noop"), pre_compaction_messages=_messages()
            )
            await recorder.emit(object(), _state("completed"))
        assert _snapshot_spans(exporter) == []
    finally:
        runtime.shutdown()


@pytest.mark.asyncio
async def test_snapshot_disabled_via_zero_chunk_size_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV, "0")
    reset_state()
    runtime, exporter = _setup_runtime()
    recorder = ContextProcessorStateRecorder(
        session_id="sub-session-1",
        context_id="context-1",
        get_session_ref=lambda: None,
    )
    try:
        tracer = runtime.get_tracer("compaction-snapshot-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "root-session-1"}
        ):
            await recorder.emit(
                object(), _state("completed"), pre_compaction_messages=_messages()
            )
        assert _snapshot_spans(exporter) == []
    finally:
        runtime.shutdown()


@pytest.mark.asyncio
async def test_chunk_size_env_override_controls_split_granularity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV, "100")
    reset_state()
    runtime, exporter = _setup_runtime()
    recorder = ContextProcessorStateRecorder(
        session_id="sub-session-1",
        context_id="context-1",
        get_session_ref=lambda: None,
    )
    try:
        tracer = runtime.get_tracer("compaction-snapshot-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "root-session-1"}
        ):
            await recorder.emit(
                object(), _state("completed"), pre_compaction_messages=_messages(count=2)
            )
        spans = _snapshot_spans(exporter)
        parts: dict[int, str] = {}
        for span in spans:
            parts.update(_collect_chunk_attrs(span))
        assert len(parts) > 1
        ordered_indexes = sorted(parts)
        for index in ordered_indexes[:-1]:
            assert len(parts[index]) == 100
        assert 0 < len(parts[ordered_indexes[-1]]) <= 100
        decoded, _ = _reassemble(spans)
        assert "original message 0" in decoded
    finally:
        runtime.shutdown()


def test_resolve_chunk_size_defaults_and_invalid_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV, raising=False)
    assert resolve_compaction_snapshot_chunk_size() == DEFAULT_COMPACTION_SNAPSHOT_CHUNK_SIZE
    monkeypatch.setenv(COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV, "not-a-number")
    assert resolve_compaction_snapshot_chunk_size() == DEFAULT_COMPACTION_SNAPSHOT_CHUNK_SIZE
    monkeypatch.setenv(COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV, "2048")
    assert resolve_compaction_snapshot_chunk_size() == 2048
    monkeypatch.setenv(COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV, "-5")
    assert resolve_compaction_snapshot_chunk_size() == 0
