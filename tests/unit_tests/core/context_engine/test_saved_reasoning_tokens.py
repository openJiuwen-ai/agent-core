# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Reasoning saved with a Responses reply is sent back, so every token counter counts what goes back."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjiuwen.core.context_engine import StringLengthCounter, TiktokenCounter
from openjiuwen.core.context_engine.token.native_tokenizer_counter import NativeTokenizerCounter
from openjiuwen.core.context_engine.token.tiktoken_model_counter import TiktokenModelCounter
from openjiuwen.core.foundation.llm import AssistantMessage


class _HuggingFaceTokenizer:
    """Stands in for a ``tokenizer.json`` artifact: each character is one token."""

    def encode(self, text):
        return SimpleNamespace(ids=list(text))


class _TiktokenEncoding:
    """Stands in for a tiktoken artifact: each character is one token."""

    def encode(self, text, allowed_special=()):
        return list(text)


def _native_counter() -> NativeTokenizerCounter:
    counter = NativeTokenizerCounter.__new__(NativeTokenizerCounter)
    counter._tokenizer = _HuggingFaceTokenizer()
    return counter


def _tiktoken_model_counter() -> TiktokenModelCounter:
    counter = TiktokenModelCounter.__new__(TiktokenModelCounter)
    counter._encoding = _TiktokenEncoding()
    return counter


_COUNTERS = [
    pytest.param(StringLengthCounter, id="string_length"),
    pytest.param(TiktokenCounter, id="tiktoken"),
    pytest.param(_native_counter, id="native_tokenizer"),
    pytest.param(_tiktoken_model_counter, id="tiktoken_model"),
]


def _reply(*reasoning: dict, origin: dict, reasoning_tokens: int = 500) -> AssistantMessage:
    saved = {"version": 1, "origin": origin, "reasoning_tokens": reasoning_tokens, "items": list(reasoning)}
    return AssistantMessage(content="Done.", metadata={"responses_items": saved})


# Origins as saved with each reply: provider key, API host, model.
_OPENAI = {"provider": "openai", "host": "api.openai.com", "model": "gpt-5.6-luna"}
_CHATGPT = {"provider": "openaiaccount", "host": "chatgpt.com", "model": "gpt-5.6-luna"}
_DEEPSEEK = {"provider": "deepseek", "host": "api.deepseek.com", "model": "deepseek-flash"}
_SELF_HOSTED = {"provider": "openai", "host": "localhost:8000", "model": "local-model"}
_TEXT = "Check the weather in Paris first. " * 5
_SUMMARY = {"type": "summary_text", "text": _TEXT}
_READABLE = {"type": "reasoning", "summary": [_SUMMARY]}
_SEALED_WITH_SUMMARY = {"type": "reasoning", "summary": [_SUMMARY], "encrypted_content": "gAAAA-sealed"}
_SEALED_ONLY = {"type": "reasoning", "summary": [], "encrypted_content": "gAAAA-sealed"}


@pytest.mark.parametrize("make_counter", _COUNTERS)
@pytest.mark.parametrize(("reply", "added"), [
    pytest.param(_reply(_READABLE, origin=_DEEPSEEK), "text", id="readable_text"),
    # The whole sealed copy goes back, so its tokens count even when a short summary came with it.
    pytest.param(_reply(_SEALED_WITH_SUMMARY, origin=_OPENAI), 500, id="sealed_with_a_summary"),
    pytest.param(_reply(_SEALED_ONLY, origin=_CHATGPT), 500, id="sealed_only"),
    pytest.param(_reply(_SEALED_WITH_SUMMARY, origin=_OPENAI, reasoning_tokens=5), "text",
                 id="summary_longer_than_the_reasoning_tokens"),
    # A text row never gets the sealed copy.
    pytest.param(_reply(_SEALED_WITH_SUMMARY, origin=_DEEPSEEK), "text", id="sealed_copy_to_a_text_row"),
    # The endpoint that wrote these takes no reasoning back.
    pytest.param(_reply(_SEALED_WITH_SUMMARY, origin=_SELF_HOSTED), 0, id="server_that_takes_nothing_back"),
    pytest.param(_reply(_SEALED_WITH_SUMMARY, origin={}), 0, id="no_origin"),
])
def test_counters_add_the_reasoning_that_goes_back_to_the_endpoint_that_wrote_it(make_counter, reply, added):
    counter = make_counter()
    plain = counter.count_messages([AssistantMessage(content="Done.")])

    expected = counter.count(_TEXT) if added == "text" else added
    assert counter.count_messages([reply]) - plain == expected


@pytest.mark.parametrize("make_counter", _COUNTERS)
def test_a_saved_value_of_an_unknown_version_adds_nothing(make_counter):
    counter = make_counter()
    unknown = AssistantMessage(content="Done.", metadata={"responses_items": {"version": 2, "items": [_READABLE]}})

    assert counter.count_messages([unknown]) == counter.count_messages([AssistantMessage(content="Done.")])
