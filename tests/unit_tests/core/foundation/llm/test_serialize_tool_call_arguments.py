# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for ToolCall.arguments persistence helpers."""
import json

from openjiuwen.core.foundation.llm.schema.tool_call import (
    normalize_persisted_tool_call_arguments,
    serialize_tool_call_arguments,
)
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput


class _Meta:
    def __repr__(self) -> str:
        return "<DebateMeta>"


def test_serialize_keeps_str_byte_for_byte():
    raw = '{"to": "*", "content": "你好"}'
    assert serialize_tool_call_arguments(raw) == raw


def test_serialize_dict_drops_debate_side_channel():
    payload = {
        "to": "release-engineer",
        "content": "收到",
        "_team_debate_meta": _Meta(),
    }
    serialized = serialize_tool_call_arguments(payload)
    assert isinstance(serialized, str)
    parsed = json.loads(serialized)
    assert parsed == {"to": "release-engineer", "content": "收到"}
    assert "_team_debate_meta" not in parsed


def test_serialize_dict_omits_interactive_input_without_default_str():
    """Execution carriers must not become dead ``repr`` strings in history."""
    resume = InteractiveInput()
    resume.update("inner-1", {"approved": True})
    payload = {
        "to": "release-engineer",
        "content": "follow-up",
        "query": resume,
    }
    serialized = serialize_tool_call_arguments(payload)
    parsed = json.loads(serialized)
    assert parsed == {"to": "release-engineer", "content": "follow-up"}
    assert "query" not in parsed
    assert "<InteractiveInput" not in serialized


def test_serialize_bare_interactive_input_is_empty_object():
    assert serialize_tool_call_arguments(InteractiveInput()) == "{}"


def test_normalize_persisted_openai_shaped_payload():
    data = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "send_message",
                    "arguments": {"content": "hi", "to": "m1"},
                },
            }
        ],
    }
    fixed = normalize_persisted_tool_call_arguments(data)
    args = fixed["tool_calls"][0]["function"]["arguments"]
    assert isinstance(args, str)
    assert json.loads(args)["to"] == "m1"
