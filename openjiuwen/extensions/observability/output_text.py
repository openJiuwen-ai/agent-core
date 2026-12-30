# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Extract the user-visible answer text from agent/team result objects."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_TEXT_KEYS = ("output", "content", "text", "answer", "result", "message", "payload", "data")
_ATTR_KEYS = ("output", "content", "text", "answer", "result", "payload", "data")


def extract_output_text(value: Any) -> str:
    """Return the answer text carried by a result, chunk or mapping.

    Team and agent results wrap the answer in mappings, ``TeamOutputSchema``
    chunks or framework result objects. Readers display the root span output as
    the final answer, so those wrappers are unwrapped here instead of stamping
    their Python representation into ``openjiuwen.span.output``.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        for key in _TEXT_KEYS:
            candidate = value.get(key)
            if candidate in (None, "", [], {}):
                continue
            text = extract_output_text(candidate)
            if text:
                return text
        error = value.get("error")
        if isinstance(error, str) and error:
            return error
        if "result_type" in value or "payload" in value:
            return ""
        return str(dict(value))
    if isinstance(value, (list, tuple)):
        parts = [extract_output_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    payload = getattr(value, "payload", None)
    if payload is not None:
        return extract_output_text(payload)
    for key in _ATTR_KEYS:
        candidate = getattr(value, key, None)
        if candidate is None or candidate is value:
            continue
        text = extract_output_text(candidate)
        if text:
            return text
    return str(value)


__all__ = ["extract_output_text"]
