# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Tests for the vcs message codec (BaseMessage <-> json dict, by role)."""
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.session.vcs.codec import (
    decode_context_state,
    decode_message,
    encode_context_state,
    encode_message,
)


def test_user_message_roundtrip():
    decoded = decode_message(encode_message(UserMessage(content="hello")))
    assert isinstance(decoded, UserMessage)
    assert decoded.role == "user"
    assert decoded.content == "hello"


def test_assistant_message_with_tool_calls_roundtrip():
    msg = AssistantMessage(
        content="",
        tool_calls=[ToolCall(id="call_1", type="function", name="search", arguments='{"q": "x"}')],
    )
    decoded = decode_message(encode_message(msg))
    assert isinstance(decoded, AssistantMessage)
    assert decoded.tool_calls is not None
    assert len(decoded.tool_calls) == 1
    assert decoded.tool_calls[0].name == "search"
    assert decoded.tool_calls[0].arguments == '{"q": "x"}'


def test_encode_coerces_in_memory_dict_arguments_to_str():
    """Rails may assign a dict onto ToolCall.arguments; encode must persist str."""
    import json

    tc = ToolCall(id="t0", type="function", name="noop", arguments="{}")
    tc_bad = ToolCall(
        id="t1",
        type="function",
        name="send_message",
        arguments='{"content":"x","to":"release-engineer"}',
    )
    tc_bad.arguments = {"content": "收到，1e2881aa", "to": "release-engineer"}
    msg = AssistantMessage(content="", tool_calls=[tc, tc_bad])
    encoded = encode_message(msg)
    args = encoded["tool_calls"][1]["function"]["arguments"]
    assert isinstance(args, str)
    assert json.loads(args) == {"content": "收到，1e2881aa", "to": "release-engineer"}


def test_decode_repairs_poisoned_checkpoint_dict_arguments():
    """Cold recover must accept already-persisted dict arguments (E-1209-1651)."""
    import json

    poisoned = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "t0",
                "type": "function",
                "function": {"name": "noop", "arguments": "{}"},
            },
            {
                "id": "t1",
                "type": "function",
                "function": {
                    "name": "send_message",
                    "arguments": {
                        "content": "收到，1e2881aa",
                        "to": "release-engineer",
                    },
                },
            },
        ],
    }
    decoded = decode_message(poisoned)
    assert isinstance(decoded, AssistantMessage)
    assert decoded.tool_calls is not None
    assert isinstance(decoded.tool_calls[1].arguments, str)
    assert json.loads(decoded.tool_calls[1].arguments)["to"] == "release-engineer"


def test_decode_context_state_skips_still_invalid_message():
    state = {
        "messages": [
            {"role": "user", "content": "ok"},
            {"role": "assistant", "content": "", "tool_calls": "not-a-list"},
            {"role": "assistant", "content": "survives"},
        ],
        "offload_messages": {},
    }
    decoded = decode_context_state(state)
    assert len(decoded["messages"]) == 2
    assert decoded["messages"][0].content == "ok"
    assert decoded["messages"][1].content == "survives"


def test_decode_context_state_drops_orphan_tool_messages_with_bad_assistant():
    """A dropped assistant with tool_calls must not leave orphan ToolMessages."""
    state = {
        "messages": [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": "",
                # Mixed valid id + illegal element → whole assistant fails validate,
                # but raw ids remain available for pair cleanup.
                "tool_calls": [
                    {
                        "id": "call_bad",
                        "type": "function",
                        "function": {"name": "x", "arguments": "{}"},
                    },
                    "not-a-tool-call",
                ],
            },
            {"role": "tool", "content": "result", "tool_call_id": "call_bad"},
            {"role": "assistant", "content": "done"},
        ],
        "offload_messages": {
            "h1": [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_off",
                            "type": "function",
                            "function": {"name": "y", "arguments": "{}"},
                        },
                        "broken",
                    ],
                },
                {"role": "tool", "content": "off", "tool_call_id": "call_off"},
                {"role": "user", "content": "keep-me"},
            ],
        },
    }
    decoded = decode_context_state(state)
    roles = [m.role for m in decoded["messages"]]
    assert roles == ["user", "assistant"]
    assert decoded["messages"][1].content == "done"
    assert all(
        not (isinstance(m, ToolMessage) and m.tool_call_id == "call_bad")
        for m in decoded["messages"]
    )

    offload = decoded["offload_messages"]["h1"]
    assert [m.role for m in offload] == ["user"]
    assert offload[0].content == "keep-me"


def test_decode_context_state_drops_assistant_group_when_tool_row_irreparable():
    """If a tool result is dropped, drop its whole assistant tool_calls group."""
    state = {
        "messages": [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_ok",
                        "type": "function",
                        "function": {"name": "search", "arguments": "{}"},
                    },
                    {
                        "id": "call_sibling",
                        "type": "function",
                        "function": {"name": "search", "arguments": "{}"},
                    },
                ],
            },
            {"role": "tool", "content": "ok", "tool_call_id": "call_ok"},
            # Fails validate (content not str/list) but keeps tool_call_id for pairing.
            {
                "role": "tool",
                "content": {"not": "text"},
                "tool_call_id": "call_sibling",
            },
            {"role": "user", "content": "next"},
        ],
        "offload_messages": {},
    }
    decoded = decode_context_state(state)
    assert [m.role for m in decoded["messages"]] == ["user"]
    assert decoded["messages"][0].content == "next"


def test_tool_message_roundtrip():
    decoded = decode_message(encode_message(ToolMessage(content="result", tool_call_id="call_1")))
    assert isinstance(decoded, ToolMessage)
    assert decoded.tool_call_id == "call_1"
    assert decoded.content == "result"


def test_system_message_roundtrip():
    decoded = decode_message(encode_message(SystemMessage(content="sys")))
    assert isinstance(decoded, SystemMessage)
    assert decoded.content == "sys"


def test_encoded_messages_are_json_native():
    encoded = encode_context_state({
        "messages": [UserMessage(content="hi"), AssistantMessage(content="yo")],
        "offload_messages": {},
    })
    assert all(isinstance(m, dict) for m in encoded["messages"])


def test_context_state_roundtrip():
    state = {
        "messages": [UserMessage(content="hi"), AssistantMessage(content="yo")],
        "offload_messages": {"h1": [UserMessage(content="big")]},
    }
    decoded = decode_context_state(encode_context_state(state))
    assert len(decoded["messages"]) == 2
    assert isinstance(decoded["messages"][0], UserMessage)
    assert decoded["messages"][1].content == "yo"
    assert decoded["offload_messages"]["h1"][0].content == "big"
