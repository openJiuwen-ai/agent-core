# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Detached consultation history and shared, redacted JEV evidence."""

from __future__ import annotations

from typing import Any

from openjiuwen.core.foundation.llm.schema.message import (
    BaseMessage,
    OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
    OPENJIUWEN_MESSAGE_ORIGIN_METADATA,
)
from openjiuwen.harness.moa.state import ProposalStore
from openjiuwen.harness.moa.verifier.redaction import redact

REFERENCE_METADATA = "_moa_reference_proposals"
MESSAGE_ID = "context_message_id"
CONSULT_TOOL = "consult_reference_models"


def reference_metadata(delivery_id: str) -> dict[str, Any]:
    """Identify advisory history without making it a new external input."""
    return {
        OPENJIUWEN_MESSAGE_ORIGIN_METADATA: OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
        REFERENCE_METADATA: delivery_id,
    }


def text_content(content: str | list[str | dict] | None) -> str:
    """Extract visible text, omitting media and reasoning blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type", "text") == "text":
            value = part.get("text")
            if isinstance(value, str):
                parts.append(value)
    return "\n".join(parts)


def freeze_history(
    messages: list[BaseMessage], store: ProposalStore | None = None, *, keep_non_text: bool = False,
) -> list[BaseMessage]:
    """Copy eligible history once, removing earlier reference results and calls."""
    consultation_ids = set()
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            if call.name == CONSULT_TOOL:
                consultation_ids.add(call.id)
    frozen = []
    for message in messages:
        if message.role not in ("user", "assistant", "tool"):
            continue
        if message.metadata.get("transient") or message.metadata.get(REFERENCE_METADATA):
            continue
        if store is not None and message.metadata.get(MESSAGE_ID) in store.previous_message_ids:
            continue
        if message.role == "tool" and (
            message.name == CONSULT_TOOL or getattr(message, "tool_call_id", None) in consultation_ids
        ):
            continue
        detached = message.model_copy(deep=True)
        calls = getattr(detached, "tool_calls", None)
        if calls:
            detached.tool_calls = [call for call in calls if call.name != CONSULT_TOOL]
        if detached.role != "tool" and not getattr(detached, "tool_calls", None):
            has_text = bool(text_content(detached.content).strip())
            has_media = keep_non_text and bool(detached.content)
            if not has_text and not has_media:
                continue
        frozen.append(detached)
    return frozen


def build_jev_state(
    messages: list[BaseMessage], recent_messages: int, user_input: str = "", *, input_message_id: str | None = None,
) -> dict[str, Any]:
    """Build shared evidence; the original input does not occupy a window slot."""
    eligible = [
        message for message in freeze_history(messages)
        if input_message_id is None or message.metadata.get(MESSAGE_ID) != input_message_id
    ]
    tool_names = {}
    for message in eligible:
        for call in getattr(message, "tool_calls", None) or []:
            if call.id is not None:
                tool_names[call.id] = call.name
    transcript = []
    for message in eligible[-recent_messages:]:
        item: dict[str, Any] = {"role": message.role, "content": redact(text_content(message.content))}
        if message.name is not None:
            item["name"] = message.name
        calls = getattr(message, "tool_calls", None)
        if calls:
            item["tool_calls"] = [
                {"id": call.id, "name": call.name, "arguments": redact(call.arguments)} for call in calls
            ]
        if message.role == "tool":
            item["tool_call_id"] = getattr(message, "tool_call_id", None)
            if message.name is None and item["tool_call_id"] in tool_names:
                item["name"] = tool_names[item["tool_call_id"]]
        transcript.append(item)
    return {"user_input": redact(user_input), "recent_messages": transcript}
