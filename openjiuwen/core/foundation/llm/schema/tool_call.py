# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""ToolCall schema and helpers for schema-legal argument persistence."""
from __future__ import annotations

import json
from typing import Any, Optional

from pydantic import BaseModel, field_validator

from openjiuwen.core.foundation.llm.utf8_sanitize import sanitize_utf8_text

# Runtime-only side channels that must not be persisted into
# ``ToolCall.arguments`` / checkpoint history. Keep them on
# ``ToolCallInputs.tool_args`` (dict) for the executing tool to consume.
TOOL_CALL_ARGUMENTS_SIDE_CHANNEL_KEYS = frozenset({
    "_team_debate_meta",
})


def _is_json_payload(value: Any) -> bool:
    """Return True when ``value`` can be ``json.dumps``'d without a default."""
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    return True


def serialize_tool_call_arguments(arguments: Any) -> str:
    """Coerce tool-call arguments to a JSON string for ``ToolCall.arguments``.

    Rails often keep a mutable dict on ``tool_args`` (including non-JSON
    side channels such as debate meta / ``InteractiveInput``).
    ``ToolCall.arguments`` is typed as ``str`` and is shared with session
    history / checkpoint encode; assigning a dict there poisons cold
    restore. This helper is the persistence boundary: drop known side
    channels and any value that is not JSON-native (do **not**
    ``default=str`` execution carriers into checkpoint history). Runtime
    callers must keep the full dict on ``tool_args`` /
    ``preparsed_tool_args`` for execution.
    """
    if isinstance(arguments, str):
        return arguments
    if isinstance(arguments, dict):
        payload: dict[str, Any] = {}
        for key, value in arguments.items():
            if key in TOOL_CALL_ARGUMENTS_SIDE_CHANNEL_KEYS:
                continue
            if not _is_json_payload(value):
                continue
            payload[key] = value
        return json.dumps(payload, ensure_ascii=False)
    if _is_json_payload(arguments):
        return json.dumps(arguments, ensure_ascii=False)
    # Non-dict execution carriers (e.g. bare InteractiveInput) must not be
    # stringified into history; callers should leave the prior str args.
    return "{}"


def normalize_persisted_tool_call_arguments(data: dict[str, Any]) -> dict[str, Any]:
    """Rewrite dict-typed tool ``arguments`` in a persisted message payload to str.

    Accepts both OpenAI nested (``function.arguments``) and flat
    (``arguments``) shapes produced by ``AssistantMessage.model_dump`` /
    older checkpoints. Returns ``data`` unchanged when there is nothing
    to fix; otherwise returns a shallow-copied payload.
    """
    tool_calls = data.get("tool_calls")
    if not tool_calls:
        return data

    changed = False
    normalized_calls: list[Any] = []
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            normalized_calls.append(tool_call)
            continue

        call_copy = dict(tool_call)
        function = call_copy.get("function")
        if isinstance(function, dict):
            function_copy = dict(function)
            arguments = function_copy.get("arguments")
            if not isinstance(arguments, str):
                function_copy["arguments"] = serialize_tool_call_arguments(arguments)
                call_copy["function"] = function_copy
                changed = True
        elif "arguments" in call_copy and not isinstance(call_copy.get("arguments"), str):
            call_copy["arguments"] = serialize_tool_call_arguments(call_copy.get("arguments"))
            changed = True
        normalized_calls.append(call_copy)

    if not changed:
        return data
    result = dict(data)
    result["tool_calls"] = normalized_calls
    return result


class ToolCall(BaseModel):
    """
    Tool Call
    Attributes:
        id: Tool call ID
        type: Tool call type
        name: Tool name
        arguments: Tool arguments
        index: Tool call index, used to distinguish multiple tool calls
        response_item_id: Optional provider response item ID for protocols
            that distinguish response item IDs from tool call IDs.
    """
    # Construction-time normalization only: pydantic v2 skips field validators
    # on attribute assignment, and enabling ``validate_assignment`` would break
    # the interrupt/resume paths that deliberately stash non-str carriers
    # (e.g. ``InteractiveInput``) into ``arguments`` copies for execution --
    # those never reach persisted context. Poison entering through construction
    # (rails handing back parsed dicts, legacy records) is still coerced here.
    # Post-construction assignment of a dict is handled at the persistence
    # boundary (``serialize_tool_call_arguments`` / codec normalize).
    id: Optional[str]
    type: str
    name: str
    arguments: str
    index: Optional[int] = None
    response_item_id: Optional[str] = None

    @field_validator("name", "arguments", mode="before")
    @classmethod
    def _normalize_inbound(cls, value: object) -> object:
        """Normalize inbound tool fragments.

        Parsed-dict ``arguments`` (e.g. handed back by a mutation rail, or
        replayed from legacy records) are coerced back to a JSON string on
        construction; lone surrogates are stripped from every inbound string
        before persistence/WS.
        """
        if isinstance(value, dict):
            value = serialize_tool_call_arguments(value)
        if isinstance(value, str):
            return sanitize_utf8_text(value)[0]
        return value
