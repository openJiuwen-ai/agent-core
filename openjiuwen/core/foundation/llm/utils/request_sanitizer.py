# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Non-mutating normalization at JSON provider request boundaries."""

from __future__ import annotations

import json
import logging
import hashlib
import time
from collections import OrderedDict
from contextvars import ContextVar
from functools import wraps
from threading import Lock
import re
from copy import deepcopy
from typing import Any

_logger = logging.getLogger(__name__)

_SURROGATE = re.compile(r"[\ud800-\udfff]")

EMPTY_TOOL_RESULT_TEXT = "Tool returned no readable content; execution status is unspecified."
EMPTY_MODEL_RESULT_TEXT = "Model returned no readable content."
EMPTY_MESSAGE_TEXT = "This message contained no readable content."


def _blank_text(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _tool_result_note(block: dict[str, Any]) -> str:
    if block.get("is_error") is True:
        return "Tool failed without an error message."
    if block.get("is_error") is False:
        return "Tool succeeded with empty output."
    return EMPTY_TOOL_RESULT_TEXT


_REQUEST_DIAGNOSTICS = ContextVar("empty_content_diagnostics", default=None)
_SEEN = OrderedDict()
_SEEN_LOCK = Lock()
_MAX_SEEN = 4096
_TTL = 300
_REPEAT_INTERVAL = 60


def _execution_identity():
    # Lazy import avoids introducing logging bootstrap dependencies at import time.
    from openjiuwen.core.common.logging.utils import get_session_id, get_member_id
    trace, member = get_session_id(), get_member_id()
    if not trace or trace == "default_trace_id":
        return None
    return (
        hashlib.sha256(str(trace).encode()).hexdigest()[:16],
        hashlib.sha256(str(member or "").encode()).hexdigest()[:16],
    )


def diagnostic_request(function):
    """Share one bounded diagnostic summary across nested conversion passes."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        if _REQUEST_DIAGNOSTICS.get() is not None:
            return function(*args, **kwargs)
        state = {"identity": _execution_identity(), "new": 0, "repeated": 0,
                 "details": [], "repeat_report": 0}
        token = _REQUEST_DIAGNOSTICS.set(state)
        try:
            return function(*args, **kwargs)
        finally:
            _REQUEST_DIAGNOSTICS.reset(token)
            if state["new"]:
                _logger.warning("event=empty_content_normalized stage=request_boundary "
                                "context=%s new_count=%d repeated_count=%d details=%s details_truncated=%s",
                                state["identity"], state["new"], state["repeated"],
                                json.dumps(state["details"], ensure_ascii=True), state["new"] > 10)
            if state["repeat_report"]:
                _logger.info("event=empty_content_repeated context=%s repeated_count=%d",
                             state["identity"], state["repeat_report"])
    return wrapped


def _log_empty(value: Any, location: str, note: str, tool_id=None) -> None:
    """Never retain or log message bodies; identifiers are escaped and bounded."""
    reason = "missing_or_null" if value is None else "empty_list" if value == [] else "blank_text"
    status = "success" if note == "Tool succeeded with empty output." else (
        "failure" if note == "Tool failed without an error message." else "unspecified")
    safe_id = str(tool_id)[:128] if tool_id is not None else None
    detail = {"location": location, "tool_call_id": safe_id, "reason": reason,
              "status": status, "action": "insert_note"}
    _logger.debug("event=empty_content_normalized detail=%s", json.dumps(detail, ensure_ascii=True))
    if status == "success" or note == EMPTY_MESSAGE_TEXT:
        return
    state = _REQUEST_DIAGNOSTICS.get()
    if state is None:
        return
    repeated = False
    if state["identity"] is not None:
        # Tool IDs survive history shifts. Positional fallback is intentionally best effort.
        message_key = hashlib.sha256(str(tool_id).encode()).hexdigest() if tool_id is not None else location
        key = (state["identity"], message_key, reason, status)
        now = time.monotonic()
        with _SEEN_LOCK:
            while _SEEN and next(iter(_SEEN.values()))[0] + _TTL <= now:
                _SEEN.popitem(last=False)
            entry = _SEEN.pop(key, None)
            repeated = entry is not None
            count = entry[2] + 1 if entry else 0
            reported = entry[1] if entry else now
            if repeated and now - reported >= _REPEAT_INTERVAL:
                state["repeat_report"] += count
                count, reported = 0, now
            _SEEN[key] = (now, reported, count)
            while len(_SEEN) > _MAX_SEEN:
                _SEEN.popitem(last=False)
    if repeated:
        state["repeated"] += 1
    else:
        state["new"] += 1
        if len(state["details"]) < 10:
            state["details"].append(detail)


def _normalize_content(content: Any, empty_note: str, text_type: str = "text",
                       location: str = "content", tool_id=None) -> Any:
    """Visit content blocks only, never tool inputs or opaque thinking data."""
    if _blank_text(content):
        if empty_note:
            _log_empty(content, location, empty_note, tool_id)
        return empty_note
    if not isinstance(content, list):
        return content
    blocks = []
    for index, block in enumerate(content):
        if isinstance(block, str):
            if block.strip():
                blocks.append({"type": text_type, "text": block})
            continue
        if isinstance(block, dict):
            if block.get("type") in {"text", "input_text", "output_text"}:
                if _blank_text(block.get("text")):
                    _logger.debug("event=empty_content_normalized stage=request_boundary "
                                  "location=%s[%d] tool_call_id=%s action=remove_text",
                                  location, index, json.dumps(str(tool_id)[:128] if tool_id is not None else None))
                    continue
            elif block.get("type") == "tool_result":
                block["content"] = _normalize_content(block.get("content"), _tool_result_note(block),
                                                       location=f"{location}[{index}].tool_result.content",
                                                       tool_id=block.get("tool_use_id"))
        blocks.append(block)
    if not blocks and empty_note:
        _log_empty(content, location, empty_note, tool_id)
    return blocks or ([{"type": text_type, "text": empty_note}] if empty_note else [])


@diagnostic_request
def normalize_model_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Clean a detached wire history, retaining empty model/tool result facts.

    Remove empty text beside useful content; preserve an entirely empty turn
    with a factual note. Tool-only assistants need no synthetic text block.
    """
    result = deepcopy(messages)
    for index, message in enumerate(result):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        tool_id = message.get("tool_call_id")
        has_non_text_result = message.get("tool_calls") or message.get("function_call") or message.get("refusal")
        if role == "assistant" and has_non_text_result:
            normalized = _normalize_content(content, "", location=f"messages[{index}].assistant.content")
            if _blank_text(normalized) or normalized == []:
                message["content"] = None
            else:
                message["content"] = normalized
            continue
        note = EMPTY_MESSAGE_TEXT
        if role == "tool":
            note = _tool_result_note(message)
        elif role == "assistant":
            note = EMPTY_MODEL_RESULT_TEXT
        location_role = role if role in ("user", "assistant", "tool", "system", "developer") else "other"
        message["content"] = _normalize_content(
            content, note, location=f"messages[{index}].{location_role}.content", tool_id=tool_id,
        )
    return result


@diagnostic_request
def sanitize_message_content(params: dict[str, Any], *, anthropic: bool = False) -> dict[str, Any]:
    """Clean wire messages and SDK overrides without changing input history.

    Walk content fields only: tool inputs and signed thinking are opaque.
    """
    result = deepcopy(params)
    bodies = [result]
    if isinstance(result.get("extra_body"), dict):
        bodies.append(result["extra_body"])
    for body in bodies:
        if isinstance(body.get("messages"), list):
            body["messages"] = normalize_model_messages(body["messages"])
        # Responses extra_body may replace the already converted input array.
        if isinstance(body.get("input"), list):
            for index, item in enumerate(body["input"]):
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "function_call_output":
                    item["output"] = _normalize_content(item.get("output"), EMPTY_TOOL_RESULT_TEXT, "input_text",
                                                        location=f"input[{index}].output", tool_id=item.get("call_id"))
                elif item.get("type", "message") == "message" and item.get("role") in {
                    "user", "assistant", "system", "developer",
                }:
                    assistant = item["role"] == "assistant"
                    item["content"] = _normalize_content(
                        item.get("content"), EMPTY_MODEL_RESULT_TEXT if assistant else EMPTY_MESSAGE_TEXT,
                        "output_text" if assistant else "input_text", location=f"input[{index}].content",
                        tool_id=item.get("id"),
                    )
        if anthropic and "system" in body:
            system = body["system"]
            if isinstance(system, list):
                blocks = []
                for block in system:
                    if isinstance(block, dict) and block.get("type") == "text" and _blank_text(block.get("text")):
                        continue
                    blocks.append(block)
                system = blocks
            if _blank_text(system) or system == []:
                body.pop("system")
            else:
                body["system"] = system
    return result


def clean_unicode(value: Any) -> Any:
    """Preserve valid pairs; replace isolated UTF-16 halves produced by DOM slicing."""
    if isinstance(value, str):
        if _SURROGATE.search(value):
            return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        return value
    if isinstance(value, dict):
        return {clean_unicode(key): clean_unicode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean_unicode(item) for item in value]
    if isinstance(value, tuple):
        return tuple(clean_unicode(item) for item in value)
    return value


def json_arguments(value: Any) -> str:
    """ToolCall permits dictionaries; provider function arguments must be JSON strings."""
    if isinstance(value, str):
        return clean_unicode(value)
    return json.dumps(clean_unicode(value if value is not None else {}), ensure_ascii=False)


def sanitize_chat_request(params: dict[str, Any]) -> dict[str, Any]:
    result = sanitize_message_content(clean_unicode(params))
    for message in result.get("messages", []):
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, dict) else None
            if isinstance(function, dict):
                function["arguments"] = json_arguments(function.get("arguments"))
    return result
