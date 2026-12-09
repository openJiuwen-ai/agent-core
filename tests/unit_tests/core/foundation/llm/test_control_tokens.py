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
