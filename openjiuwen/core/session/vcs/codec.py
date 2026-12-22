# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Message <-> json-dict codec for vcs.

``BaseMessage`` has no discriminated union, so calling ``model_validate`` on
the base class would silently drop subclass fields (``tool_calls`` /
``tool_call_id``). We therefore dispatch by ``role`` to the concrete subclass.
``AssistantMessage.model_dump`` emits OpenAI-shaped ``tool_calls`` and its
``model_validator(mode="before")`` accepts that same shape back, so the
encode/decode round-trip is symmetric.

Persistence boundary for tool arguments: rails may leave ``ToolCall.arguments``
as a dict in memory (pydantic ``validate_assignment`` defaults to off). Encoding
and decoding both coerce dict arguments to JSON strings so cold restore cannot
fail pydantic ``arguments: str`` validation on poisoned checkpoints.
"""
from __future__ import annotations

from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    BaseMessage,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.tool_call import (
    normalize_persisted_tool_call_arguments,
)

_ROLE_TO_CLASS: dict[str, type[BaseMessage]] = {
    "user": UserMessage,
    "assistant": AssistantMessage,
    "system": SystemMessage,
    "tool": ToolMessage,
}


def encode_message(message: BaseMessage) -> dict:
    """Encode a BaseMessage to a json-native dict."""
    payload = message.model_dump(mode="json")
    if isinstance(payload, dict) and payload.get("role") == "assistant":
        return normalize_persisted_tool_call_arguments(payload)
    return payload


def decode_message(data: dict) -> BaseMessage:
    """Decode a json dict back to the proper BaseMessage subclass by role."""
    if isinstance(data, dict) and data.get("role") == "assistant":
        data = normalize_persisted_tool_call_arguments(data)
    cls = _ROLE_TO_CLASS.get(data.get("role"), BaseMessage)
    return cls.model_validate(data)


def encode_context_state(state: dict) -> dict:
    """Encode a ``SessionModelContext.save_state()`` result to json-native form.

    Args:
        state: ``{"messages": [BaseMessage], "offload_messages": {handle: [BaseMessage]}}``.

    Returns:
        The same shape with every message replaced by its json dict.
    """
    messages = [encode_message(m) for m in state.get("messages", [])]
    offload_raw = state.get("offload_messages") or {}
    offload = {
        handle: [encode_message(m) for m in msgs]
        for handle, msgs in offload_raw.items()
    }
    return {"messages": messages, "offload_messages": offload}


def _decode_message_best_effort(data: dict) -> BaseMessage | None:
    """Decode one message; return None when a single bad entry cannot be repaired."""
    try:
        return decode_message(data)
    except Exception as exc:  # noqa: BLE001 - checkpoint must not die on one bad row
        logger.warning(
            "[vcs.codec] skip undecodable checkpoint message role=%r err=%s",
            data.get("role") if isinstance(data, dict) else None,
            exc,
        )
        return None


def _tool_call_ids_from_raw(data: dict[str, Any]) -> set[str]:
    """Collect tool-call ids from a still-raw checkpoint message dict."""
    ids: set[str] = set()
    role = data.get("role")
    if role == "assistant":
        tool_calls = data.get("tool_calls")
        if not isinstance(tool_calls, list):
            return ids
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            call_id = tool_call.get("id")
            if isinstance(call_id, str) and call_id:
                ids.add(call_id)
    elif role == "tool":
        call_id = data.get("tool_call_id")
        if isinstance(call_id, str) and call_id:
            ids.add(call_id)
    return ids


def _tool_call_ids_from_message(message: BaseMessage) -> set[str]:
    """Collect tool-call ids from a decoded message."""
    ids: set[str] = set()
    if isinstance(message, AssistantMessage) and message.tool_calls:
        for tool_call in message.tool_calls:
            call_id = getattr(tool_call, "id", None)
            if isinstance(call_id, str) and call_id:
                ids.add(call_id)
    elif isinstance(message, ToolMessage):
        call_id = message.tool_call_id
        if isinstance(call_id, str) and call_id:
            ids.add(call_id)
    return ids


def _drop_broken_tool_pairs(
        messages: list[BaseMessage],
        broken_ids: set[str],
) -> tuple[list[BaseMessage], int]:
    """Drop assistant/tool messages that would leave an illegal tool sequence.

    OpenAI-compatible backends reject histories where a ``tool`` message has no
    matching ``assistant.tool_calls``, or where an assistant tool_call has no
    matching tool result after we already dropped its partner. Prefer dropping
    the whole assistant+tools group over restoring an orphan row.
    """
    if not broken_ids:
        return messages, 0

    pair_dropped = 0
    changed = True
    current = messages
    while changed:
        changed = False
        kept: list[BaseMessage] = []
        for message in current:
            if isinstance(message, ToolMessage):
                call_id = message.tool_call_id
                if isinstance(call_id, str) and call_id in broken_ids:
                    pair_dropped += 1
                    changed = True
                    continue
            elif isinstance(message, AssistantMessage) and message.tool_calls:
                call_ids = _tool_call_ids_from_message(message)
                if call_ids & broken_ids:
                    broken_ids |= call_ids
                    pair_dropped += 1
                    changed = True
                    continue
            kept.append(message)
        current = kept
    return current, pair_dropped


def _decode_messages_best_effort(raw_messages: list[Any] | None) -> list[BaseMessage]:
    """Decode a message list, skipping irreparable rows while keeping tool pairs."""
    messages: list[BaseMessage] = []
    decode_dropped = 0
    broken_ids: set[str] = set()

    for raw in raw_messages or []:
        data = raw if isinstance(raw, dict) else {}
        message = _decode_message_best_effort(data)
        if message is None:
            decode_dropped += 1
            broken_ids |= _tool_call_ids_from_raw(data)
            continue
        messages.append(message)

    messages, pair_dropped = _drop_broken_tool_pairs(messages, broken_ids)

    if decode_dropped or pair_dropped:
        logger.warning(
            "[vcs.codec] checkpoint message decode degraded "
            "decode_dropped=%d pair_dropped=%d broken_tool_call_ids=%d",
            decode_dropped,
            pair_dropped,
            len(broken_ids),
        )
    return messages


def decode_context_state(state: dict) -> dict:
    """Decode a json context state back to BaseMessage objects.

    Inverse of :func:`encode_context_state`. Dict-typed tool arguments are
    coerced to JSON strings before validation; a still-invalid single message
    is skipped so one poisoned row cannot block cold recover of the session.
    Orphan ``tool`` / ``assistant.tool_calls`` partners of a dropped row are
    removed together so the restored history stays backend-legal.
    """
    messages = _decode_messages_best_effort(state.get("messages"))
    offload_raw = state.get("offload_messages") or {}
    offload: dict[str, list[BaseMessage]] = {}
    for handle, msgs in offload_raw.items():
        offload[handle] = _decode_messages_best_effort(msgs)
    return {"messages": messages, "offload_messages": offload}
