# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Line envelope and CRC32 framing for the JSONL checkpointer.

One frame is one physical line::

    {"v":1,"seq":0,"ts":1733000000.123,"ns":"agent","entity_id":"card-1","op":"step","payload":{},"crc":123}\\n

``crc`` is ``zlib.crc32`` over the canonical JSON (``sort_keys``, compact
separators, ``ensure_ascii=False``, ``allow_nan=False``) of the other fields,
following the convention of ``openjiuwen/core/session/vcs/backend.py``. The
codec is deliberately strict: anything that is not a complete, well-typed,
CRC-valid frame decodes to ``None`` so the reader can stop and truncate there
(event-sourced logs must never skip over a bad frame).
"""

import json
import math
import zlib
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = 1

_FIELDS_WITHOUT_CRC = ("v", "seq", "ts", "ns", "entity_id", "op", "payload")
_ALL_FIELDS = frozenset(_FIELDS_WITHOUT_CRC) | {"crc"}
_MAX_CRC = 0xFFFFFFFF


@dataclass(frozen=True)
class JsonlEnvelope:
    """One decoded/encodable log frame. ``payload`` must already be JSON-safe."""

    v: int
    seq: int
    ts: float
    ns: str
    entity_id: str
    op: str
    payload: dict
    crc: int

    def fields_without_crc(self) -> dict:
        return {name: getattr(self, name) for name in _FIELDS_WITHOUT_CRC}


def _canonical(fields: dict) -> str:
    return json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def compute_crc(fields_without_crc: dict) -> int:
    """CRC32 (unsigned 32 bit) over the canonical JSON of ``fields_without_crc``."""
    return zlib.crc32(_canonical(fields_without_crc).encode("utf-8")) & _MAX_CRC


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def build_envelope(seq: int, ts: float, ns: str, entity_id: str, op: str, payload: dict) -> JsonlEnvelope:
    """Validate the inputs and return an envelope with a freshly computed ``crc``.

    Raises ``ValueError`` for invalid arguments or a payload that is not
    strictly JSON-encodable (e.g. contains ``NaN``/``Infinity`` or objects).
    """
    if not _is_int(seq) or seq < 0:
        raise ValueError(f"seq must be a non-negative int, got {seq!r}")
    if not _is_number(ts) or not math.isfinite(ts):
        raise ValueError(f"ts must be a finite number, got {ts!r}")
    for name, value in (("ns", ns), ("entity_id", entity_id), ("op", op)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    if not isinstance(payload, dict):
        raise ValueError(  # noqa: TRY004 - documented contract: invalid input -> ValueError
            f"payload must be a dict, got {type(payload).__name__}"
        )
    fields = {
        "v": PROTOCOL_VERSION,
        "seq": seq,
        "ts": ts,
        "ns": ns,
        "entity_id": entity_id,
        "op": op,
        "payload": payload,
    }
    try:
        crc = compute_crc(fields)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValueError(f"payload is not strictly JSON-encodable: {exc}") from exc
    return JsonlEnvelope(crc=crc, **fields)


def encode_line(envelope: JsonlEnvelope) -> bytes:
    """Serialize ``envelope`` as one ``\\n``-terminated UTF-8 line (crc taken from the envelope)."""
    body = {**envelope.fields_without_crc(), "crc": envelope.crc}
    try:
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return text.encode("utf-8") + b"\n"
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValueError(f"envelope is not strictly JSON-encodable: {exc}") from exc


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name} is not allowed")


def decode_line(raw_line: bytes) -> JsonlEnvelope | None:
    """Decode one physical line; return ``None`` for any torn/corrupt/CRC-mismatched frame."""
    if not raw_line.endswith(b"\n"):
        return None
    try:
        data = json.loads(raw_line[:-1].decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != _ALL_FIELDS:
        return None
    if data["v"] != PROTOCOL_VERSION or not _is_int(data["v"]):
        return None
    if not _is_int(data["seq"]) or data["seq"] < 0:
        return None
    if not _is_number(data["ts"]):
        return None
    for name in ("ns", "entity_id", "op"):
        if not isinstance(data[name], str) or not data[name]:
            return None
    if not isinstance(data["payload"], dict):
        return None
    if not _is_int(data["crc"]) or not 0 <= data["crc"] <= _MAX_CRC:
        return None
    fields = {name: data[name] for name in _FIELDS_WITHOUT_CRC}
    try:
        expected = compute_crc(fields)
    except (TypeError, ValueError, UnicodeEncodeError):
        return None
    if data["crc"] != expected:
        return None
    return JsonlEnvelope(crc=data["crc"], **fields)
