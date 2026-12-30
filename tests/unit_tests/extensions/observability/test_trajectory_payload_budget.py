# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import base64
import hashlib
import json

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.runtime import ObservabilityRuntime
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_INPUT_MESSAGES,
    OJ_SESSION_ID,
    OJ_TRAJECTORY_PAYLOAD,
)
from openjiuwen.extensions.observability.span_context import reset_state
from openjiuwen.extensions.observability.trajectory_events import (
    DEFAULT_GEN_AI_ATTR_MAX_BYTES,
    DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES,
    DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS,
    GEN_AI_ATTR_MAX_BYTES_ENV,
    TRAJECTORY_PAYLOAD_MAX_BYTES_ENV,
    TRAJECTORY_PAYLOAD_MAX_CHUNKS_ENV,
    budget_guard_json_array,
    emit_context_window_commit,
    emit_native_trajectory_event,
    record_native_trajectory_log_event,
    resolve_gen_ai_attr_max_bytes,
    resolve_trajectory_payload_max_bytes,
    resolve_trajectory_payload_max_chunks,
)
from openjiuwen.extensions.observability.callback_handler import (
    _slim_tool_definitions_for_telemetry,
)


def _setup_runtime() -> tuple[ObservabilityRuntime, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    runtime = ObservabilityRuntime()
    runtime.initialize(
        ObservabilityConfig(
            enabled=True,
            service_name="trajectory-payload-budget-test",
            sample_rate=1.0,
        ),
        span_exporter_override=exporter,
    )
    return runtime, exporter


def _spans_named(exporter: InMemorySpanExporter, name: str) -> list:
    return [span for span in exporter.get_finished_spans() if span.name == name]


def test_resolve_budget_defaults_and_invalid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TRAJECTORY_PAYLOAD_MAX_BYTES_ENV, raising=False)
    assert resolve_trajectory_payload_max_bytes() == DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES
    monkeypatch.setenv(TRAJECTORY_PAYLOAD_MAX_BYTES_ENV, "not-a-number")
    assert resolve_trajectory_payload_max_bytes() == DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES
    monkeypatch.setenv(TRAJECTORY_PAYLOAD_MAX_BYTES_ENV, "9000")
    assert resolve_trajectory_payload_max_bytes() == 9000
    monkeypatch.setenv(TRAJECTORY_PAYLOAD_MAX_BYTES_ENV, "0")
    assert resolve_trajectory_payload_max_bytes() == 0


def test_payload_under_budget_passes_through() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    try:
        tracer = runtime.get_tracer("budget-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "session-1"}
        ) as parent:
            emit_native_trajectory_event(
                tracer=tracer,
                parent_span=parent,
                event_kind="context.window.commit",
                payload={"window_id": "w1", "messages": ["m1", "m2"]},
            )
        spans = _spans_named(exporter, "context.window.commit")
        assert len(spans) == 1
        parsed = json.loads(spans[0].attributes[OJ_TRAJECTORY_PAYLOAD])
        assert parsed == {"window_id": "w1", "messages": ["m1", "m2"]}
        assert _spans_named(exporter, "context.window.commit.chunk") == []
    finally:
        runtime.shutdown()


def test_oversized_payload_becomes_envelope_plus_chunks() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    payload = {"blob": "x" * 40000}
    try:
        tracer = runtime.get_tracer("budget-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "session-1"}
        ) as parent:
            emit_native_trajectory_event(
                tracer=tracer,
                parent_span=parent,
                event_kind="context.window.commit",
                payload=payload,
            )
        main = _spans_named(exporter, "context.window.commit")
        chunks = _spans_named(exporter, "context.window.commit.chunk")
        assert len(main) == 1
        envelope = json.loads(main[0].attributes[OJ_TRAJECTORY_PAYLOAD])
        assert envelope["trajectory.payload.truncated"] is True
        assert envelope["original_bytes"] > 40000
        assert envelope["chunk_total"] > 1
        # Grouped emission: chunks ship 30-per-event as span attributes,
        # not one span per chunk (APM span-quota friendly).
        expected_events = -(
            -min(envelope["chunk_total"], DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS) // 30
        )
        assert len(chunks) == expected_events
        # Reassemble chunks from grouped attributes: b64 -> original payload.
        parts: dict[int, str] = {}
        for span in chunks:
            meta = json.loads(span.attributes[OJ_TRAJECTORY_PAYLOAD])
            assert meta["source_event_kind"] == "context.window.commit"
            assert meta["chunk_total"] == envelope["chunk_total"]
            assert "chunk_b64" not in meta
            count = 0
            for key, value in span.attributes.items():
                prefix = "openjiuwen.trajectory.chunk."
                if not key.startswith(prefix):
                    continue
                suffix = key[len(prefix) :]
                if not suffix.isdigit():
                    continue
                assert len(value.encode("ascii")) <= 8192
                parts[int(suffix)] = value
                count += 1
            assert count == span.attributes["openjiuwen.trajectory.chunk.count"]
            assert len(span.attributes) <= 128
        assert sorted(parts.keys()) == list(range(len(parts)))
        decoded = base64.b64decode("".join(parts[i] for i in sorted(parts))).decode("utf-8")
        assert json.loads(decoded) == payload
        assert envelope["content_sha256"] == hashlib.sha256(decoded.encode("utf-8")).hexdigest()
        # Main envelope stays under the deployed budget.
        assert len(main[0].attributes[OJ_TRAJECTORY_PAYLOAD].encode("utf-8")) <= (
            DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES
        )
    finally:
        runtime.shutdown()


def test_chunk_cap_env_override_and_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TRAJECTORY_PAYLOAD_MAX_CHUNKS_ENV, raising=False)
    assert resolve_trajectory_payload_max_chunks() == DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS
    monkeypatch.setenv(TRAJECTORY_PAYLOAD_MAX_CHUNKS_ENV, "3")
    assert resolve_trajectory_payload_max_chunks() == 3
    monkeypatch.setenv(TRAJECTORY_PAYLOAD_MAX_CHUNKS_ENV, "0")
    assert resolve_trajectory_payload_max_chunks() == 1  # floor


def test_chunk_emission_capped_for_huge_payloads() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    payload = {"blob": "y" * 1200000}
    try:
        tracer = runtime.get_tracer("budget-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "session-1"}
        ) as parent:
            emit_native_trajectory_event(
                tracer=tracer,
                parent_span=parent,
                event_kind="context.window.commit",
                payload=payload,
            )
        chunks = _spans_named(exporter, "context.window.commit.chunk")
        expected_events = -(-DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS // 30)
        assert len(chunks) == expected_events
        emitted = sum(span.attributes["openjiuwen.trajectory.chunk.count"] for span in chunks)
        assert emitted == DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS
        main = _spans_named(exporter, "context.window.commit")
        envelope = json.loads(main[0].attributes[OJ_TRAJECTORY_PAYLOAD])
        assert envelope["chunk_total"] > DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS
        assert envelope["chunks_emitted"] == DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS
        last_meta = json.loads(chunks[-1].attributes[OJ_TRAJECTORY_PAYLOAD])
        assert last_meta["chunk_index_end"] == DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS - 1
    finally:
        runtime.shutdown()


def test_envelope_preserves_small_scalar_metadata() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    payload = {
        "window_id": "win-123",
        "transition_kind": "compaction",
        "caused_by_operation_id": "op-abc",
        "compaction_processor": "DialogueCompressor",
        "messages": ["m"] * 5,
        "blob": "x" * 40000,
    }
    try:
        tracer = runtime.get_tracer("budget-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "session-1"}
        ) as parent:
            emit_native_trajectory_event(
                tracer=tracer,
                parent_span=parent,
                event_kind="context.window.commit",
                payload=payload,
            )
        main = _spans_named(exporter, "context.window.commit")
        envelope = json.loads(main[0].attributes[OJ_TRAJECTORY_PAYLOAD])
        # Compaction correlation metadata must survive the envelope swap.
        assert envelope["window_id"] == "win-123"
        assert envelope["transition_kind"] == "compaction"
        assert envelope["caused_by_operation_id"] == "op-abc"
        assert envelope["compaction_processor"] == "DialogueCompressor"
        assert envelope["trajectory.payload.truncated"] is True
        # Oversized list fields stay out of the envelope.
        assert "messages" not in envelope
    finally:
        runtime.shutdown()


def test_commit_messages_are_fingerprinted_under_budget() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    huge = "z" * 120000
    messages = [
        {"message_id": "m-1", "role": "user", "content": "hello world"},
        {"message_id": "m-2", "role": "assistant", "content": huge},
        {"message_id": "m-3", "role": "user", "content": "bye"},
    ]
    try:
        tracer = runtime.get_tracer("budget-test")
        with tracer.start_as_current_span(
            "llm.call", attributes={OJ_SESSION_ID: "session-1"}
        ) as llm_span:
            # Prime the epoch baseline with a small first window so the big
            # commit below is a non-baseline (fingerprinted) one. Its insert
            # delta carries the new bodies, so the payload goes through the
            # budget guard: envelope + grouped chunk attributes.
            emit_context_window_commit(
                tracer=tracer,
                llm_span=llm_span,
                messages=[{"message_id": "m-0", "role": "user", "content": "seed"}],
                request_purpose="chat",
            )
            emit_context_window_commit(
                tracer=tracer,
                llm_span=llm_span,
                messages=messages,
                request_purpose="chat",
            )
        main = _spans_named(exporter, "context.window.commit")
        assert len(main) == 2
        envelope = json.loads(main[1].attributes[OJ_TRAJECTORY_PAYLOAD])
        assert envelope["trajectory.payload.truncated"] is True
        assert "messages" not in envelope
        # Reassemble the big commit payload from the grouped chunk attributes
        # (same rule the cloud consumer applies: order by chunk_index_start,
        # then per-event chunk indices; b64 parts concatenate).
        b64_parts: list[str] = []
        chunk_spans = _spans_named(exporter, "context.window.commit.chunk")
        for chunk_span in sorted(
            chunk_spans,
            key=lambda s: json.loads(s.attributes[OJ_TRAJECTORY_PAYLOAD])["chunk_index_start"],
        ):
            attrs = chunk_span.attributes
            idx = 0
            while f"openjiuwen.trajectory.chunk.{idx}" in attrs:
                b64_parts.append(attrs[f"openjiuwen.trajectory.chunk.{idx}"])
                idx += 1
        assert b64_parts
        payload = json.loads(base64.b64decode("".join(b64_parts)).decode("utf-8"))
        assert payload["messages_count"] == 3
        fingerprints = payload["messages"]
        assert len(fingerprints) == 3
        assert fingerprints[0]["message_id"] == "m-1"
        assert fingerprints[0]["role"] == "user"
        assert fingerprints[0]["chars"] == len("hello world")
        assert fingerprints[1]["chars"] == len(huge)
        # The messages field stays fingerprint-only; raw bodies ride the
        # delta insert ops, which the budget guard chunked safely.
        assert all("content" not in f for f in fingerprints)
        assert fingerprints[2]["sha256"] == hashlib.sha256(b"bye").hexdigest()
    finally:
        runtime.shutdown()


def test_env_zero_disables_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TRAJECTORY_PAYLOAD_MAX_BYTES_ENV, "0")
    reset_state()
    runtime, exporter = _setup_runtime()
    try:
        tracer = runtime.get_tracer("budget-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "session-1"}
        ) as parent:
            emit_native_trajectory_event(
                tracer=tracer,
                parent_span=parent,
                event_kind="context.window.commit",
                payload={"blob": "x" * 40000},
            )
        assert _spans_named(exporter, "context.window.commit.chunk") == []
        main = _spans_named(exporter, "context.window.commit")
        raw = main[0].attributes[OJ_TRAJECTORY_PAYLOAD]
        assert "trajectory.payload.truncated" not in raw
        assert len(raw) > DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES
    finally:
        runtime.shutdown()


def test_log_event_channel_uses_envelope_only() -> None:
    reset_state()
    runtime, exporter = _setup_runtime()
    try:
        tracer = runtime.get_tracer("budget-test")
        with tracer.start_as_current_span(
            "agent.step", attributes={OJ_SESSION_ID: "session-1"}
        ) as parent:
            emitted = record_native_trajectory_log_event(
                parent_span=parent,
                event_kind="tool.progress",
                payload={"blob": "z" * 40000},
            )
        assert emitted is True
        span = exporter.get_finished_spans()[0]
        events = [event for event in span.events if event.name == "tool.progress"]
        assert len(events) == 1
        envelope = json.loads(events[0].attributes[OJ_TRAJECTORY_PAYLOAD])
        assert envelope["trajectory.payload.truncated"] is True
        assert envelope["original_bytes"] > 40000
        assert envelope["chunk_total"] == 0
    finally:
        runtime.shutdown()


def test_slim_tool_definitions_valid_json_under_budget() -> None:
    tools = [
        {
            "name": f"tool_{index}",
            "description": "d" * 300,
            "parameters": {"properties": {f"p{j}": {"type": "string"} for j in range(20)}},
        }
        for index in range(50)
    ]
    slim = _slim_tool_definitions_for_telemetry(tools, DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES)
    encoded = slim.encode("utf-8")
    assert len(encoded) <= DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES
    parsed = json.loads(slim)
    assert isinstance(parsed, list)
    first = parsed[0]
    assert first["name"] == "tool_0"
    assert first["description"].endswith("…[truncated]")
    assert len(first["parameter_names"]) == 20
    markers = [entry for entry in parsed if entry.get("_truncated")]
    assert len(markers) == 1
    kept = len(parsed) - 1
    assert kept >= 10
    # Trailing marker reports the remaining count.
    assert markers[0]["name"] == f"...+{50 - kept} more (slimmed)"


def test_slim_tool_definitions_small_set_kept_intact() -> None:
    tools = [
        {"name": "read_file", "description": "Read a file", "parameters": {"properties": {"path": {"type": "string"}}}},
        {"name": "list_dir", "description": "List a directory"},
    ]
    slim = _slim_tool_definitions_for_telemetry(tools, DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES)
    parsed = json.loads(slim)
    assert [entry["name"] for entry in parsed] == ["read_file", "list_dir"]
    assert parsed[0]["description"] == "Read a file"
    assert parsed[0]["parameter_names"] == ["path"]
    assert all(not entry.get("_truncated") for entry in parsed)

class _SdkToolLike:
    """Plain SDK tool object: no model_dump, only instance attributes."""

    def __init__(self, name: str, description: str) -> None:
        self.type = "function"
        self.name = name
        self.description = description


class _SdkMessageLike:
    def __init__(self, role: str, content: str) -> None:
        self.role = role
        self.content = content


def test_json_compatible_extracts_plain_sdk_tool_objects() -> None:
    from openjiuwen.extensions.observability.callback_handler import _json_compatible

    tool = _SdkToolLike("tools_search", "Search the registry")
    normalized = _json_compatible([tool])
    assert isinstance(normalized[0], dict)
    assert normalized[0]["name"] == "tools_search"
    assert normalized[0]["type"] == "function"
    assert "Search the registry" in normalized[0]["description"]


def test_fingerprint_handles_sdk_message_objects() -> None:
    from openjiuwen.extensions.observability.trajectory_events import (
        _fingerprint_window_messages,
    )

    messages = [
        _SdkMessageLike("system", "be brief"),
        _SdkMessageLike("user", "hello world"),
    ]
    fingerprints = _fingerprint_window_messages(messages)
    assert [f["role"] for f in fingerprints] == ["system", "user"]
    assert fingerprints[1]["chars"] == len("hello world")
    assert fingerprints[1]["sha256"] == hashlib.sha256(b"hello world").hexdigest()


class _FakeToolSpan:
    def __init__(self):
        self.attrs = {}

    def set_attribute(self, key, value):
        self.attrs[key] = value


def test_tool_result_bounded_chunks_oversized_output() -> None:
    import base64 as _b64
    import hashlib as _hl

    from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler

    span = _FakeToolSpan()
    big = "读" * 6000  # 18000 UTF-8 bytes, well past the 7500 budget
    OtelCallbackHandler._set_tool_result_bounded(span, big)
    env = json.loads(span.attrs["gen_ai.tool.call.result"])
    assert env["trajectory.payload.truncated"] is True
    assert env["original_bytes"] == 18000
    chunk_keys = sorted(
        k for k in span.attrs if k.startswith("gen_ai.tool.call.result.chunk.")
    )
    assert len(chunk_keys) == env["chunk_total"] >= 2
    joined = "".join(span.attrs[k] for k in chunk_keys)
    assert _b64.b64decode(joined).decode("utf-8") == big
    assert env["content_sha256"] == _hl.sha256(big.encode("utf-8")).hexdigest()


def test_tool_result_bounded_small_output_passthrough() -> None:
    from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler

    span = _FakeToolSpan()
    OtelCallbackHandler._set_tool_result_bounded(span, "ok result")
    assert span.attrs["gen_ai.tool.call.result"] == "ok result"
    assert span.attrs["gen_ai.tool.output"] == "ok result"
    assert not any(k.startswith("gen_ai.tool.call.result.chunk.") for k in span.attrs)


# ---------------------------------------------------------------------------
# Structured gen_ai array guard: the array contract must survive the budget
# ---------------------------------------------------------------------------


def _long_conversation_messages(count: int = 300) -> list[dict]:
    """1 system + N user messages, the shape the team UT sends."""
    messages = [{"role": "system", "parts": [{"type": "text", "content": "sys"}]}]
    messages += [
        {"role": "user", "parts": [{"type": "text", "content": f"msg-{i}"}]}
        for i in range(count)
    ]
    return messages


def test_resolve_gen_ai_attr_max_bytes_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GEN_AI_ATTR_MAX_BYTES_ENV, raising=False)
    assert resolve_gen_ai_attr_max_bytes() == DEFAULT_GEN_AI_ATTR_MAX_BYTES
    monkeypatch.setenv(GEN_AI_ATTR_MAX_BYTES_ENV, "not-a-number")
    assert resolve_gen_ai_attr_max_bytes() == DEFAULT_GEN_AI_ATTR_MAX_BYTES
    monkeypatch.setenv(GEN_AI_ATTR_MAX_BYTES_ENV, "9000")
    assert resolve_gen_ai_attr_max_bytes() == 9000
    monkeypatch.setenv(GEN_AI_ATTR_MAX_BYTES_ENV, "0")
    assert resolve_gen_ai_attr_max_bytes() == 0


def test_budget_guard_json_array_under_budget_untouched() -> None:
    serialized = json.dumps(
        [{"role": "user", "parts": [{"type": "text", "content": "hi"}]}],
        ensure_ascii=False,
    )
    rendered, metadata = budget_guard_json_array(serialized, DEFAULT_GEN_AI_ATTR_MAX_BYTES)
    assert rendered == serialized
    assert metadata is None


def test_budget_guard_json_array_default_keeps_long_conversation() -> None:
    # Existing contract: a 301-message conversation (~18KB serialized) stays
    # fully recorded under the DEFAULT budget — no trimming, no metadata.
    serialized = json.dumps(_long_conversation_messages(), ensure_ascii=False)
    assert len(serialized.encode("utf-8")) > DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES
    rendered, metadata = budget_guard_json_array(
        serialized, resolve_gen_ai_attr_max_bytes()
    )
    assert rendered == serialized
    assert metadata is None


def test_budget_guard_json_array_caps_bodies_without_dropping_entries() -> None:
    # A few messages with one huge body: bodies are capped in place, every
    # entry survives, and metadata rides separately.
    messages = [
        {"role": "system", "parts": [{"type": "text", "content": "sys"}]},
        {"role": "user", "parts": [{"type": "text", "content": "x" * 20000}]},
        {"role": "user", "parts": [{"type": "text", "content": "tail"}]},
    ]
    serialized = json.dumps(messages, ensure_ascii=False)
    rendered, metadata = budget_guard_json_array(serialized, 7500)
    parsed = json.loads(rendered)
    assert isinstance(parsed, list)
    assert len(parsed) == 3
    assert "dropped_entries" not in metadata
    assert len(rendered.encode("utf-8")) <= 7500
    big = parsed[1]["parts"][0]["content"]
    assert big.endswith("…")
    assert len(big.encode("utf-8")) < 20000
    # Small bodies stay intact when the cap is above them.
    assert parsed[0]["parts"][0]["content"] == "sys"
    assert parsed[2]["parts"][0]["content"] == "tail"


def test_budget_guard_json_array_tight_budget_stays_a_list() -> None:
    # Under a tight (APM-constrained) budget the attribute must still parse
    # as a JSON list: the scalar envelope is reserved for scalar payloads.
    serialized = json.dumps(_long_conversation_messages(), ensure_ascii=False)
    rendered, metadata = budget_guard_json_array(serialized, 7500)
    parsed = json.loads(rendered)
    assert isinstance(parsed, list)
    assert len(parsed) >= 1
    assert len(rendered.encode("utf-8")) <= 7500
    assert metadata["truncated"] is True
    assert metadata["original_bytes"] == len(serialized.encode("utf-8"))
    assert metadata["content_sha256"] == hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()
    # The structure floor (300 entries) alone exceeds the budget, so the
    # oldest entries are dropped; the most recent messages survive.
    assert metadata["dropped_entries"] == 301 - len(parsed)
    roles = [entry.get("role") for entry in parsed]
    assert roles[-1] == "user"
    kept_contents = [
        part.get("content", "")
        for entry in parsed
        for part in entry.get("parts", [])
    ]
    assert kept_contents[-1] == "msg-299"


def test_budget_guard_json_array_zero_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GEN_AI_ATTR_MAX_BYTES_ENV, "0")
    serialized = json.dumps(_long_conversation_messages(), ensure_ascii=False)
    rendered, metadata = budget_guard_json_array(
        serialized, resolve_gen_ai_attr_max_bytes()
    )
    assert rendered == serialized
    assert metadata is None


def test_set_gen_ai_array_attribute_records_sibling_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.extensions.observability.callback_handler import (
        _set_gen_ai_array_attribute,
    )

    span = _FakeToolSpan()
    serialized = json.dumps(
        [{"role": "user", "parts": [{"type": "text", "content": "读" * 6000}]}],
        ensure_ascii=False,
    )
    monkeypatch.setenv(GEN_AI_ATTR_MAX_BYTES_ENV, "7500")
    _set_gen_ai_array_attribute(span, GEN_AI_INPUT_MESSAGES, serialized)
    parsed = json.loads(span.attrs[GEN_AI_INPUT_MESSAGES])
    # The value stays a list even though the body blew the budget.
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0]["role"] == "user"
    assert len(parsed[0]["parts"][0]["content"]) < 6000
    # Trimming metadata rides on sibling attributes, not in the value.
    assert span.attrs["gen_ai.input.messages.truncated"] is True
    assert span.attrs["gen_ai.input.messages.original_bytes"] == len(
        serialized.encode("utf-8")
    )
    assert span.attrs["gen_ai.input.messages.sha256"] == hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()
    assert "gen_ai.input.messages.dropped_entries" not in span.attrs


def test_set_gen_ai_array_attribute_under_budget_writes_no_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.extensions.observability.callback_handler import (
        _set_gen_ai_array_attribute,
    )

    monkeypatch.delenv(GEN_AI_ATTR_MAX_BYTES_ENV, raising=False)
    span = _FakeToolSpan()
    serialized = json.dumps(
        [{"role": "user", "parts": [{"type": "text", "content": "hi"}]}],
        ensure_ascii=False,
    )
    _set_gen_ai_array_attribute(span, GEN_AI_INPUT_MESSAGES, serialized)
    assert span.attrs[GEN_AI_INPUT_MESSAGES] == serialized
    assert not any(k.startswith("gen_ai.input.messages.") for k in span.attrs)
