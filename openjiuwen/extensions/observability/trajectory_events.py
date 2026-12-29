# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Immutable native trajectory event emission."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import uuid
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry.trace import Span, SpanKind, Status, StatusCode, Tracer, set_span_in_context

from openjiuwen.core.common.logging import logger
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_REQUEST_MODEL,
    OJ_COMPACTION_CHUNK_INDEX,
    OJ_COMPACTION_CHUNK_TOTAL,
    OJ_COMPACTION_CONTENT_SHA256,
    OJ_COMPACTION_MESSAGE_COUNT,
    OJ_CONTEXT_OPERATION_ID,
    OJ_REQUEST_ID,
    OJ_RUN_ID,
    OJ_SESSION_ID,
    OJ_STEP_ID,
    OJ_STEP_NUMBER,
    OJ_AGENT_MODE,
    OJ_TRAJECTORY_EVENT_ID,
    OJ_TRAJECTORY_EVENT_KIND,
    OJ_TRAJECTORY_PAYLOAD,
    OJ_TRAJECTORY_RECORDED_AT_UNIX_NANO,
    OJ_TRAJECTORY_RECORD_KIND,
    OJ_TRAJECTORY_REQUEST_ID,
    OJ_TRAJECTORY_SCHEMA_VERSION,
    OJ_TRAJECTORY_SEQUENCE_EPOCH,
    OJ_TRAJECTORY_SESSION_ID,
    OJ_TRAJECTORY_STEP_ID,
    OJ_TRAJECTORY_SUBJECT_ID,
    OJ_TRAJECTORY_SUBJECT_SEQUENCE,
    OJ_TRAJECTORY_TURN_ID,
    OJ_TRACE_SCHEMA_VERSION,
    OJ_TURN_ID,
    OJ_TURN_NUMBER,
    OJ_EXECUTION_SUBJECT_ID,
    OJ_EXECUTION_SUBJECT_DISPLAY_NAME,
    OJ_EXECUTION_SUBJECT_KIND,
    OJ_EXECUTION_SUBJECT_PARENT_ID,
    OJ_EXECUTION_SUBJECT_SESSION_ID,
)
from openjiuwen.extensions.observability.span_context import (
    advance_context_window,
    consume_context_window_compaction,
    next_trajectory_subject_position,
)


TRAJECTORY_PAYLOAD_MAX_BYTES_ENV = "OPENJIUWEN_TRAJECTORY_PAYLOAD_MAX_BYTES"
# APM backends truncate (or drop spans with) oversized attribute values at
# ~8192 UTF-8 bytes. JSON serialized with ensure_ascii=False keeps CJK as
# multibyte, so a payload under this byte budget never gets cut mid-string
# into invalid JSON. 0 disables the guard (legacy behaviour).
DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES = 7500
# Cap on chunk spans per oversized payload so one huge event cannot flood
# the span stream; the envelope always reports the true chunk_total.
DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS = 128
TRAJECTORY_PAYLOAD_MAX_CHUNKS_ENV = "OPENJIUWEN_TRAJECTORY_PAYLOAD_MAX_CHUNKS"

# gen_ai.input.messages / gen_ai.system_instructions / gen_ai.output.messages
# are structured attributes consumed as JSON ARRAYS (team prompt views,
# backend projection and the Langfuse export iterate the parsed list), so
# the scalar envelope of budget_guard_json_text must never replace them.
# Instead budget_guard_json_array keeps the array shape, caps message
# bodies in place and reports trimming on sibling attributes. The default
# keeps the "long conversations record every message" contract (300 small
# messages serialize to ~18KB) while still bounding the 100KB+ prompts
# from the golden-trace incident; APM-constrained deployments can tighten
# it per environment.
GEN_AI_ATTR_MAX_BYTES_ENV = "OPENJIUWEN_GEN_AI_ATTR_MAX_BYTES"
DEFAULT_GEN_AI_ATTR_MAX_BYTES = 65536


def resolve_trajectory_payload_max_chunks() -> int:
    """Resolve the chunk-span cap; must stay >= 1."""
    raw = os.getenv(TRAJECTORY_PAYLOAD_MAX_CHUNKS_ENV)
    if raw is None:
        return DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS


def budget_guard_json_text(value: str, budget: int) -> str:
    """Keep an attribute value inside the APM byte budget: oversized payloads
    become a self-describing envelope (still valid JSON) instead of an
    over-limit raw string that backend flow control drops the whole span for
    (golden-trace incident: steps 7-11 llm.call spans vanished with 100KB+
    gen_ai.input.messages). Full bodies stay recoverable from compaction
    snapshots / window commit chunks.
    """
    encoded = value.encode("utf-8", "replace")
    if budget <= 0 or len(encoded) <= budget:
        return value
    return json.dumps(
        {
            "truncated": True,
            "original_bytes": len(encoded),
            "content_sha256": hashlib.sha256(encoded).hexdigest(),
            "preview": value[: max(0, budget // 4)],
        },
        ensure_ascii=False,
    )


def resolve_gen_ai_attr_max_bytes() -> int:
    """Resolve the structured gen_ai attribute byte budget; 0 disables."""
    raw = os.getenv(GEN_AI_ATTR_MAX_BYTES_ENV)
    if raw is None:
        return DEFAULT_GEN_AI_ATTR_MAX_BYTES
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_GEN_AI_ATTR_MAX_BYTES


# Body-bearing message fields the array guard may cap in place; identity
# fields (role / type / name / ids) stay intact so every array entry keeps
# its consumer-facing semantics.
_TRIMMABLE_FIELD_NAMES = ("content", "text", "response", "arguments")
_TRIM_MARKER = "…"


def _cap_utf8_text(text: str, max_bytes: int) -> str:
    """Cap one string to at most ``max_bytes`` UTF-8 bytes on a character boundary."""
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= max_bytes:
        return text
    marker_len = len(_TRIM_MARKER.encode("utf-8"))
    cut = max(0, max_bytes - marker_len) if max_bytes > marker_len else max(0, max_bytes)
    while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
        cut -= 1
    trimmed = encoded[:cut].decode("utf-8", "replace")
    if max_bytes > marker_len:
        return trimmed + _TRIM_MARKER
    return trimmed


def _iter_trimmable_strings(node: Any):
    """Yield ``(container, key)`` for every body-bearing string field."""
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and key in _TRIMMABLE_FIELD_NAMES:
                yield node, key
            elif isinstance(value, (dict, list)):
                yield from _iter_trimmable_strings(value)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                yield from _iter_trimmable_strings(item)


def budget_guard_json_array(
    serialized: str,
    budget: int,
) -> tuple[str, dict[str, Any] | None]:
    """Keep a JSON-array attribute an array while honouring a byte budget.

    Structured gen_ai attributes are consumed as lists: the team prompt
    view, backend projection and the Langfuse export iterate ``json.loads``
    of the value, so the scalar envelope of ``budget_guard_json_text`` must
    never replace them. When the serialized array exceeds ``budget``, body
    fields are capped in place (leading slice plus a ``…`` marker) so every
    entry survives; if the empty-body structure alone still exceeds the
    budget, the OLDEST entries are dropped geometrically (the most recent
    messages — the active context — survive; at least one entry stays).
    The trimming metadata (truncated / original_bytes / content_sha256 /
    dropped_entries) is returned separately so callers record it on
    sibling attributes instead of folding it into the value.
    """
    encoded = serialized.encode("utf-8", "replace")
    if budget <= 0 or len(encoded) <= budget:
        return serialized, None
    items = json.loads(serialized)
    if not isinstance(items, list):
        # No array contract to preserve: the scalar envelope fits here.
        return budget_guard_json_text(serialized, budget), None
    original_total = len(items)
    metadata: dict[str, Any] = {
        "truncated": True,
        "original_bytes": len(encoded),
        "content_sha256": hashlib.sha256(encoded).hexdigest(),
    }
    dropped = 0
    rendered = serialized
    while True:
        # Re-parse per drop round: each retry re-opens the full body budget
        # for the surviving entries (capping only ever shrinks in place).
        working = json.loads(serialized)[dropped:] if dropped else items
        targets = list(_iter_trimmable_strings(working))
        if targets:
            # Cap every body to the byte share left after the untrimmable
            # structure. ``len(encoded)`` is the ORIGINAL size, so scale the
            # structure down to the survivors — an estimate the render
            # check below is the authority for. JSON escaping makes the
            # split approximate, so re-render and halve until it fits.
            body_bytes = sum(
                len(container[key].encode("utf-8", "replace"))
                for container, key in targets
            )
            structure_bytes = (
                (len(encoded) - body_bytes) * len(working) // original_total
            )
            cap = max(0, (budget - structure_bytes) // len(targets))
            for _ in range(10):
                for container, key in targets:
                    container[key] = _cap_utf8_text(container[key], cap)
                rendered = json.dumps(working, ensure_ascii=False, default=str)
                if len(rendered.encode("utf-8")) <= budget or cap <= 0:
                    break
                cap //= 2
        else:
            rendered = json.dumps(working, ensure_ascii=False, default=str)
        if len(rendered.encode("utf-8")) <= budget or len(working) <= 1:
            break
        # Estimates missed (JSON escaping, per-entry variance): the empty-body
        # structure alone overflows, so drop the oldest half of the entries
        # and retry with a fresh body budget for the survivors.
        dropped = min(original_total - 1, dropped + max(1, len(working) // 2))
    if dropped:
        metadata["dropped_entries"] = dropped
    return rendered, metadata


def _normalize_message_for_telemetry(message: Any) -> dict[str, Any] | None:
    """Dict-ify any message form (SDK object / pydantic / relay-injected) and
    recover an empty ``content`` from common alternate fields (text/blocks/parts).

    Relay-injected history messages often carry their body in ``text`` or
    ``blocks`` while ``content`` stays None — without this fallback the first
    window fingerprints as chars=0 and the payload messages render empty.
    """
    if isinstance(message, dict):
        data = dict(message)
    else:
        candidate = getattr(message, "__dict__", None)
        if isinstance(candidate, dict) and candidate:
            data = dict(candidate)
        else:
            model_dump = getattr(message, "model_dump", None)
            if callable(model_dump):
                try:
                    dumped = model_dump(mode="json")
                    data = dict(dumped) if isinstance(dumped, dict) else None
                except Exception:
                    data = None
            else:
                data = None
            if data is None:
                return None
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        for alt in ("text", "parts", "blocks"):
            val = data.get(alt)
            if isinstance(val, str) and val.strip():
                data["content"] = val
                break
            if isinstance(val, list):
                texts: list[str] = []
                for item in val:
                    if isinstance(item, dict):
                        t = item.get("text")
                        if not isinstance(t, str) or not t.strip():
                            t = item.get("content")
                        if isinstance(t, str) and t.strip():
                            texts.append(t)
                    elif isinstance(item, str) and item.strip():
                        texts.append(item)
                if texts:
                    data["content"] = "\n".join(texts)
                    break
    return data


def _fingerprint_window_messages(messages: Any) -> list[dict[str, Any]]:
    """Compact per-message fingerprints: identity, size, content hash."""
    fingerprints: list[dict[str, Any]] = []
    for message in messages:
        data = _normalize_message_for_telemetry(message)
        if data is None:
            fingerprints.append({
                "role": "unknown",
                "chars": 0,
                "sha256": hashlib.sha256(b"").hexdigest(),
            })
            continue
        content = data.get("content")
        text = content if isinstance(content, str) else ("" if content is None else str(content))
        fingerprints.append({
            "message_id": data.get("message_id"),
            "role": data.get("role") or data.get("type"),
            "chars": len(text),
            "sha256": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
        })
    return fingerprints


def _inline_window_messages(messages: Any) -> list[dict[str, Any]]:
    """Epoch baseline view: normalized full bodies (content fallback chain)."""
    inlined: list[dict[str, Any]] = []
    for message in messages:
        data = _normalize_message_for_telemetry(message)
        if data is None:
            inlined.append({"role": "unknown", "content": ""})
            continue
        inlined.append({
            "message_id": data.get("message_id"),
            "role": data.get("role") or data.get("type"),
            "content": data.get("content"),
        })
    return inlined


def resolve_trajectory_payload_max_bytes() -> int:
    """Resolve the per-payload byte budget; 0 disables the guard."""
    raw = os.getenv(TRAJECTORY_PAYLOAD_MAX_BYTES_ENV)
    if raw is None:
        return DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES


def _serialize_trajectory_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _emit_trajectory_payload_chunks(
    *,
    tracer: Tracer,
    parent_span: Span,
    event_kind: str,
    payload: dict[str, Any],
    serialized: str,
    budget: int,
) -> dict[str, Any]:
    """Chunk an oversized payload and return the compact envelope for the main event."""
    encoded = serialized.encode("utf-8")
    content_sha256 = hashlib.sha256(encoded).hexdigest()
    envelope: dict[str, Any] = {
        "trajectory.payload.truncated": True,
        "original_bytes": len(encoded),
        "content_sha256": content_sha256,
        "chunk_total": 0,
    }
    # Preserve small scalar fields of the original payload (ids, kinds,
    # compaction correlation) so the envelope never swallows metadata the
    # trace pipeline needs for joins.
    for key, value in payload.items():
        if key in envelope or isinstance(value, (list, dict)):
            continue
        try:
            rendered = json.dumps({key: value}, ensure_ascii=False, default=str)
        except Exception as exc:
            # A field that cannot render is dropped from the envelope; keep
            # the reason in the debug log instead of swallowing it silently.
            logger.debug("otel: trajectory envelope field {} dropped: {}", key, exc)
            continue
        if len(rendered.encode("utf-8")) <= 512:
            envelope[key] = value
    # Too-small budgets cannot fit a chunk payload under the same budget;
    # emit the envelope only instead of recursing into oversized chunks.
    if budget < 2400:
        return envelope
    encoded_b64 = base64.b64encode(encoded).decode("ascii")
    # Leave room for the chunk payload metadata (envelope fields ~1.1KB).
    chunk_size = max(1024, min(6144, budget - 1200))
    chunks = [encoded_b64[i:i + chunk_size] for i in range(0, len(encoded_b64), chunk_size)]
    chunk_total = len(chunks)
    emitted = min(chunk_total, resolve_trajectory_payload_max_chunks())
    # Ship chunks as span attributes grouped 30 per event: a compaction storm
    # can produce hundreds of chunks at once, and one-span-per-chunk bursts
    # past APM per-second span quotas (silently dropped server-side).
    # Grouping keeps bursts ~30x smaller; each b64 chunk stays under the
    # 8192-byte attribute-value cap and 62 attrs/event under the 128 limit.
    group_size = 30
    for group_start in range(0, emitted, group_size):
        group_end = min(group_start + group_size, emitted)
        chunk_attrs: dict[str, Any] = {
            f"openjiuwen.trajectory.chunk.{idx}": chunks[idx]
            for idx in range(group_start, group_end)
        }
        chunk_attrs.update({
            f"openjiuwen.trajectory.chunk.{idx}.sha256": hashlib.sha256(
                chunks[idx].encode("ascii")
            ).hexdigest()
            for idx in range(group_start, group_end)
        })
        chunk_attrs["openjiuwen.trajectory.chunk.range"] = f"{group_start}-{group_end - 1}"
        chunk_attrs["openjiuwen.trajectory.chunk.count"] = group_end - group_start
        emit_native_trajectory_event(
            tracer=tracer,
            parent_span=parent_span,
            event_kind=f"{event_kind}.chunk",
            payload={
                "source_event_kind": event_kind,
                "chunk_index_start": group_start,
                "chunk_index_end": group_end - 1,
                "chunk_total": chunk_total,
                "content_sha256": content_sha256,
            },
            extra_attributes=chunk_attrs,
        )
    envelope["chunk_total"] = chunk_total
    if emitted < chunk_total:
        envelope["chunks_emitted"] = emitted
    return envelope


def emit_native_trajectory_event(
    *,
    tracer: Tracer,
    parent_span: Span,
    event_kind: str,
    payload: dict[str, Any],
    subject_sequence: int | None = None,
    sequence_epoch: str | None = None,
    extra_attributes: dict[str, Any] | None = None,
) -> Span | None:
    """Emit one immutable v2 event using the parent's concrete owner."""
    if not parent_span.is_recording():
        return None
    session_id = str(parent_span.attributes.get(OJ_SESSION_ID) or "")
    subject_id = str(parent_span.attributes.get(OJ_EXECUTION_SUBJECT_ID) or "main")
    if subject_sequence is None and sequence_epoch is None:
        resolved_epoch, sequence = next_trajectory_subject_position(
            session_id=session_id,
            subject_id=subject_id,
        )
    elif subject_sequence is not None and sequence_epoch is not None:
        resolved_epoch = sequence_epoch
        sequence = subject_sequence
    else:
        raise ValueError("subject_sequence and sequence_epoch must be provided together")
    event_id = uuid.uuid4().hex
    parent_context = set_span_in_context(parent_span, otel_context.get_current())
    span = tracer.start_span(name=event_kind, context=parent_context, kind=SpanKind.INTERNAL)
    recorded_at = time.time_ns()
    serialized = _serialize_trajectory_payload(payload)
    budget = resolve_trajectory_payload_max_bytes()
    if 0 < budget and len(serialized.encode("utf-8")) > budget:
        payload = _emit_trajectory_payload_chunks(
            tracer=tracer,
            parent_span=parent_span,
            event_kind=event_kind,
            payload=payload,
            serialized=serialized,
            budget=budget,
        )
        serialized = _serialize_trajectory_payload(payload)
    attributes: dict[str, Any] = {
        OJ_TRAJECTORY_SCHEMA_VERSION: "2",
        OJ_TRAJECTORY_EVENT_ID: event_id,
        OJ_TRAJECTORY_EVENT_KIND: event_kind,
        OJ_TRAJECTORY_SUBJECT_ID: subject_id,
        OJ_TRAJECTORY_SEQUENCE_EPOCH: resolved_epoch,
        OJ_TRAJECTORY_SUBJECT_SEQUENCE: sequence,
        OJ_TRAJECTORY_SESSION_ID: session_id,
        OJ_TRAJECTORY_RECORDED_AT_UNIX_NANO: recorded_at,
        OJ_TRAJECTORY_PAYLOAD: serialized,
        OJ_TRAJECTORY_RECORD_KIND: "event",
        OJ_TRACE_SCHEMA_VERSION: "2",
    }
    for source_key, target_key in (
        (OJ_TURN_ID, OJ_TRAJECTORY_TURN_ID),
        (OJ_STEP_ID, OJ_TRAJECTORY_STEP_ID),
        (OJ_REQUEST_ID, OJ_TRAJECTORY_REQUEST_ID),
    ):
        value = parent_span.attributes.get(source_key)
        if value not in (None, ""):
            attributes[target_key] = str(value)
    for routing_key in (
        OJ_SESSION_ID,
        OJ_REQUEST_ID,
        OJ_RUN_ID,
        OJ_AGENT_MODE,
        OJ_TURN_NUMBER,
        OJ_STEP_NUMBER,
        OJ_EXECUTION_SUBJECT_ID,
        OJ_EXECUTION_SUBJECT_DISPLAY_NAME,
        OJ_EXECUTION_SUBJECT_KIND,
        OJ_EXECUTION_SUBJECT_PARENT_ID,
        OJ_EXECUTION_SUBJECT_SESSION_ID,
        GEN_AI_REQUEST_MODEL,
    ):
        value = parent_span.attributes.get(routing_key)
        if value not in (None, ""):
            attributes[routing_key] = value
    if extra_attributes:
        attributes.update(extra_attributes)
    for key, value in attributes.items():
        span.set_attribute(key, value)
    span.set_status(Status(StatusCode.OK))
    span.end()
    return span


def record_native_trajectory_log_event(
    *,
    parent_span: Span,
    event_kind: str,
    payload: dict[str, Any],
) -> bool:
    """Record one immutable trajectory event on the current short-lived Span."""
    if not parent_span.is_recording():
        return False
    session_id = str(parent_span.attributes.get(OJ_SESSION_ID) or "")
    subject_id = str(parent_span.attributes.get(OJ_EXECUTION_SUBJECT_ID) or "main")
    sequence_epoch, sequence = next_trajectory_subject_position(
        session_id=session_id,
        subject_id=subject_id,
    )
    recorded_at = time.time_ns()
    serialized = _serialize_trajectory_payload(payload)
    budget = resolve_trajectory_payload_max_bytes()
    if 0 < budget and len(serialized.encode("utf-8")) > budget:
        # Span-event channel has no tracer to emit chunk child spans; replace
        # the oversized payload with a self-describing envelope only.
        encoded = serialized.encode("utf-8")
        payload = {
            "trajectory.payload.truncated": True,
            "original_bytes": len(encoded),
            "content_sha256": hashlib.sha256(encoded).hexdigest(),
            "chunk_total": 0,
        }
        serialized = _serialize_trajectory_payload(payload)
    attributes: dict[str, Any] = {
        OJ_TRAJECTORY_SCHEMA_VERSION: "2",
        OJ_TRAJECTORY_EVENT_ID: uuid.uuid4().hex,
        OJ_TRAJECTORY_EVENT_KIND: event_kind,
        OJ_TRAJECTORY_SUBJECT_ID: subject_id,
        OJ_TRAJECTORY_SEQUENCE_EPOCH: sequence_epoch,
        OJ_TRAJECTORY_SUBJECT_SEQUENCE: sequence,
        OJ_TRAJECTORY_SESSION_ID: session_id,
        OJ_TRAJECTORY_RECORDED_AT_UNIX_NANO: recorded_at,
        OJ_TRAJECTORY_PAYLOAD: serialized,
    }
    for source_key, target_key in (
        (OJ_TURN_ID, OJ_TRAJECTORY_TURN_ID),
        (OJ_STEP_ID, OJ_TRAJECTORY_STEP_ID),
        (OJ_REQUEST_ID, OJ_TRAJECTORY_REQUEST_ID),
    ):
        value = parent_span.attributes.get(source_key)
        if value not in (None, ""):
            attributes[target_key] = str(value)
    parent_span.add_event(event_kind, attributes=attributes, timestamp=recorded_at)
    return True


def emit_context_window_commit(
    *,
    tracer: Tracer,
    llm_span: Span,
    messages: list[dict[str, Any]],
    request_purpose: str,
    model: str | None = None,
) -> Span | None:
    """Emit one ended context.window.commit child span."""
    session_id = str(llm_span.attributes.get(OJ_SESSION_ID) or "")
    subject_id = str(llm_span.attributes.get(OJ_EXECUTION_SUBJECT_ID) or "main")
    window_id = uuid.uuid4().hex
    sequence_epoch, sequence, base_window_id, delta, is_epoch_baseline = advance_context_window(
        session_id=session_id,
        subject_id=subject_id,
        window_id=window_id,
        messages=messages,
    )
    if is_epoch_baseline:
        # First window of an epoch: inline full bodies (normalized). No
        # compaction snapshot exists yet, so fingerprints alone would leave
        # the first window without recoverable content (golden-trace
        # verdict: epoch_baseline 首窗口内联消息正文全空). Overflow goes
        # through the same payload budget guard (chunked attributes) as
        # every other commit.
        window_messages: Any = _inline_window_messages(messages)
    else:
        # Full message bodies blow past the APM attribute byte budget; later
        # commits record fingerprints (identity + size + content hash) so
        # window composition stays verifiable without triggering chunking.
        # Full text is captured by compaction.snapshot at compaction
        # boundaries.
        window_messages = _fingerprint_window_messages(messages)
    payload = {
        "window_id": window_id,
        "base_window_id": base_window_id,
        "complete": True,
        "messages": window_messages,
        "messages_count": len(messages),
        "delta": delta,
        "request_purpose": request_purpose,
    }
    if is_epoch_baseline:
        payload.update({
            "transition_kind": "epoch_baseline",
            "baseline_reason": "runtime_epoch_start",
        })
    compaction = consume_context_window_compaction(
        session_id=session_id,
        subject_id=subject_id,
        request_id=str(llm_span.attributes.get(OJ_REQUEST_ID) or ""),
        step_id=str(llm_span.attributes.get(OJ_STEP_ID) or ""),
    )
    if compaction is not None:
        caused_by_operation_id, compaction_processor = compaction
        payload.update({
            "caused_by_operation_id": caused_by_operation_id,
            "input_window_id": base_window_id,
            "output_window_id": window_id,
        })
        if compaction_processor:
            payload["compaction_processor"] = compaction_processor
        if is_epoch_baseline:
            payload["correlation_kind"] = "compaction"
        else:
            payload["transition_kind"] = "compaction"
    # The event fires from the provider's LLM_INPUT hook, before the span
    # enrichment layer is guaranteed to have stamped gen_ai.request.model on
    # the parent (the invoke hook may not carry the model). Stamp the model
    # on the child so the commit event is self-contained for trace pipelines
    # that analyse spans without joining back to the parent llm.call.
    extra_attributes: dict[str, Any] | None = None
    model_name = str(model or "").strip()
    if model_name and model_name.lower() != "unknown" and not llm_span.attributes.get(GEN_AI_REQUEST_MODEL):
        extra_attributes = {GEN_AI_REQUEST_MODEL: model_name}
    return emit_native_trajectory_event(
        tracer=tracer,
        parent_span=llm_span,
        event_kind="context.window.commit",
        payload=payload,
        subject_sequence=sequence,
        sequence_epoch=sequence_epoch,
        extra_attributes=extra_attributes,
    )


COMPACTION_SNAPSHOT_EVENT_KIND = "compaction.snapshot"
COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV = "OPENJIUWEN_COMPACTION_SNAPSHOT_CHUNK_SIZE"
# Base64 chars per chunk. The payload attribute stays under the OTel
# attribute_value_max_length (10240 in the deployed telemetry config) once
# ~700 chars of per-chunk metadata are added on top.
DEFAULT_COMPACTION_SNAPSHOT_CHUNK_SIZE = 6144


def resolve_compaction_snapshot_chunk_size() -> int:
    """Resolve the snapshot chunk size (base64 chars); 0 disables snapshots."""
    raw = os.getenv(COMPACTION_SNAPSHOT_CHUNK_SIZE_ENV)
    if raw is None:
        return DEFAULT_COMPACTION_SNAPSHOT_CHUNK_SIZE
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_COMPACTION_SNAPSHOT_CHUNK_SIZE


def emit_compaction_snapshot(
    *,
    tracer: Tracer,
    parent_span: Span,
    operation_id: str,
    processor: str,
    phase: str,
    messages: list[Any],
    session_id: str,
    context_id: str,
) -> int:
    """Emit the full pre-compaction window as chunked trajectory event spans.

    The serialized message array is base64-encoded and sliced into chunks so
    each ``compaction.snapshot`` span stays below the attribute length limit.
    Chunks are reassembled by ``chunk_index``; ``content_sha256`` verifies the
    decoded full text. Returns the number of chunk spans emitted.
    """
    chunk_size = resolve_compaction_snapshot_chunk_size()
    if chunk_size <= 0 or not messages or not parent_span.is_recording():
        return 0
    serialized = json.dumps(
        [
            message.model_dump(mode="json") if hasattr(message, "model_dump") else str(message)
            for message in messages
        ],
        ensure_ascii=False,
        default=str,
    )
    encoded = serialized.encode("utf-8")
    content_sha256 = hashlib.sha256(encoded).hexdigest()
    encoded_b64 = base64.b64encode(encoded).decode("ascii")
    chunks = [encoded_b64[index:index + chunk_size] for index in range(0, len(encoded_b64), chunk_size)]
    chunk_total = len(chunks)
    # Ship chunks as span attributes grouped 30 per event: a single 740K-char
    # window alone produces ~190 chunks, and one-span-per-chunk bursts past
    # APM per-second span quotas (silently dropped server-side). Each event
    # keeps the full snapshot metadata in its payload, so any single event
    # still identifies the snapshot it belongs to.
    group_size = 30
    for group_start in range(0, chunk_total, group_size):
        group_end = min(group_start + group_size, chunk_total)
        chunk_attrs: dict[str, Any] = {
            f"openjiuwen.trajectory.chunk.{idx}": chunks[idx]
            for idx in range(group_start, group_end)
        }
        chunk_attrs.update({
            f"openjiuwen.trajectory.chunk.{idx}.sha256": hashlib.sha256(
                chunks[idx].encode("ascii")
            ).hexdigest()
            for idx in range(group_start, group_end)
        })
        chunk_attrs["openjiuwen.trajectory.chunk.range"] = f"{group_start}-{group_end - 1}"
        chunk_attrs["openjiuwen.trajectory.chunk.count"] = group_end - group_start
        payload = {
            "snapshot_kind": "pre_compaction",
            "operation_id": operation_id,
            "processor": processor,
            "phase": phase,
            "session_id": session_id,
            "context_id": context_id,
            "message_count": len(messages),
            "total_chars": len(serialized),
            "content_sha256": content_sha256,
            "chunk_index_start": group_start,
            "chunk_index_end": group_end - 1,
            "chunk_total": chunk_total,
        }
        emit_native_trajectory_event(
            tracer=tracer,
            parent_span=parent_span,
            event_kind=COMPACTION_SNAPSHOT_EVENT_KIND,
            payload=payload,
            extra_attributes={
                OJ_CONTEXT_OPERATION_ID: operation_id,
                OJ_COMPACTION_CHUNK_INDEX: group_start,
                OJ_COMPACTION_CHUNK_TOTAL: chunk_total,
                OJ_COMPACTION_MESSAGE_COUNT: len(messages),
                OJ_COMPACTION_CONTENT_SHA256: content_sha256,
                **chunk_attrs,
            },
        )
    return chunk_total


__all__ = [
    "COMPACTION_SNAPSHOT_EVENT_KIND",
    "DEFAULT_GEN_AI_ATTR_MAX_BYTES",
    "DEFAULT_TRAJECTORY_PAYLOAD_MAX_BYTES",
    "DEFAULT_TRAJECTORY_PAYLOAD_MAX_CHUNKS",
    "budget_guard_json_array",
    "budget_guard_json_text",
    "emit_compaction_snapshot",
    "emit_context_window_commit",
    "emit_native_trajectory_event",
    "record_native_trajectory_log_event",
    "resolve_compaction_snapshot_chunk_size",
    "resolve_gen_ai_attr_max_bytes",
    "resolve_trajectory_payload_max_bytes",
    "resolve_trajectory_payload_max_chunks",
]
