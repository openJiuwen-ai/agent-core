# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from openjiuwen.core.foundation.llm.utils.control_tokens import (
    contains_model_control_token,
    strip_model_control_tokens,
)


def test_strip_removes_every_occurrence():
    text = "梳理证据：\n-<|message_end|>梳理证据：\n3.<|message_end|>"
    assert strip_model_control_tokens(text) == "梳理证据：\n-梳理证据：\n3."


def test_strip_keeps_text_without_tokens():
    assert strip_model_control_tokens("plain <|other|> text") == "plain <|other|> text"
    assert strip_model_control_tokens("") == ""


def test_strip_passes_non_str_through():
    assert strip_model_control_tokens(None) is None
    parts = [{"type": "text", "text": "<|message_end|>"}]
    assert strip_model_control_tokens(parts) is parts


def test_contains_detects_only_listed_tokens():
    assert contains_model_control_token("abc<|message_end|>")
    assert not contains_model_control_token("abc<|im_start|>")
    assert not contains_model_control_token(None)


def test_history_replay_strips_tokens_from_assistant_messages():
    """Sessions persisted before the fix still hold leaked tokens; replay must drop them."""
    from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
    from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient

    converted = BaseModelClient._convert_messages_to_dict([
        UserMessage(content="列证据<|message_end|>"),
        AssistantMessage(content="", reasoning_content="梳理：\n-<|message_end|>"),
        AssistantMessage(content="答复<|message_end|>"),
    ])

    assert converted[0]["content"] == "列证据<|message_end|>", "user text is not touched"
    assert converted[1]["reasoning_content"] == "梳理：\n-"
    assert converted[2]["content"] == "答复"
    assert converted[2]["reasoning_content"] == ""


def test_history_replay_strips_tokens_from_assistant_dicts():
    from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient

    original = {"role": "assistant", "content": "", "reasoning_content": "x<|message_end|>"}
    converted = BaseModelClient._convert_messages_to_dict([
        {"role": "user", "content": "q"},
        original,
        {"role": "assistant", "tool_calls": []},
    ])

    assert converted[1]["reasoning_content"] == "x"
    assert original["reasoning_content"] == "x<|message_end|>", "caller-owned dicts are not mutated"
    assert "content" not in converted[2]
    assert converted[2]["reasoning_content"] == ""
