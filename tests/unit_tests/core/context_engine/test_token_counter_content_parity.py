# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Every token counter must price message content the way it is sent.

Model-visible plain text (``str`` content, ``text`` blocks) is priced verbatim,
structured image blocks are priced by pixels only, and unknown non-text blocks
are priced from sanitized compact JSON. All counters share one pricing rule, so
these tests run the same content through each of them.
"""

from __future__ import annotations

import base64
import time
from unittest.mock import MagicMock

import pytest

from openjiuwen.core.context_engine.context.context_utils import ContextUtils
from openjiuwen.core.context_engine.token.encode_guard import estimate_tokens
from openjiuwen.core.context_engine.token.native_tokenizer_counter import NativeTokenizerCounter
from openjiuwen.core.context_engine.token.string_length_counter import StringLengthCounter
from openjiuwen.core.context_engine.token.tiktoken_counter import TiktokenCounter
from openjiuwen.core.context_engine.token.tiktoken_model_counter import TiktokenModelCounter
from openjiuwen.core.foundation.llm import UserMessage

_PAYLOAD = "Qk1+Zx/9" * 4_000
_DATA_URL = "data:image/png;base64," + _PAYLOAD
_PLACEHOLDER = "[image:data-url-omitted]"
_SMALL_PNG_URL = "data:image/png;base64," + base64.b64encode(
    b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
    + (64).to_bytes(4, "big") + (64).to_bytes(4, "big") + b"\x08\x06\x00\x00\x00"
).decode()


def _build_native_counter(tmp_path) -> NativeTokenizerCounter:
    """Character-level tokenizer: one token per character, deterministic."""
    from tokenizers import Regex, Tokenizer, models, pre_tokenizers

    tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Split(Regex(r"[\s\S]"), "isolated")
    path = tmp_path / "tokenizer.json"
    tokenizer.save(str(path))
    return NativeTokenizerCounter(path)


def _build_tiktoken_model_counter(tmp_path) -> TiktokenModelCounter:
    """Byte-level BPE vocabulary with no merges."""
    path = tmp_path / "tiktoken.model"
    lines = [f"{base64.b64encode(bytes([i])).decode()} {i}" for i in range(256)]
    path.write_text("\n".join(lines), encoding="utf-8")
    return TiktokenModelCounter(path)


@pytest.fixture(params=["tiktoken", "native", "tiktoken_model", "string_length", "context_utils"])
def measure(request, tmp_path):
    """Return ``content -> tokens`` for each counter under test."""
    kind = request.param
    if kind == "tiktoken":
        counter = TiktokenCounter()
        return lambda content: counter.count_messages([UserMessage(content=content)])
    if kind == "native":
        counter = _build_native_counter(tmp_path)
        return lambda content: counter.count_messages([UserMessage(content=content)])
    if kind == "tiktoken_model":
        counter = _build_tiktoken_model_counter(tmp_path)
        return lambda content: counter.count_messages([UserMessage(content=content)])
    if kind == "string_length":
        counter = StringLengthCounter()
        return lambda content: counter.count_messages([UserMessage(content=content)])
    return ContextUtils.estimate_tokens


def test_plain_string_with_base64_is_priced_verbatim(measure) -> None:
    embedded = measure(f"output: {_DATA_URL} end")
    placeholder = measure(f"output: {_PLACEHOLDER} end")
    assert embedded > placeholder * 50
    assert embedded >= len(_PAYLOAD) // 10

    longer = measure(f"output: {_DATA_URL}{_PAYLOAD} end")
    assert longer > embedded


def test_text_block_with_base64_is_priced_verbatim(measure) -> None:
    as_block = measure([{"type": "text", "text": f"output: {_DATA_URL} end"}])
    placeholder = measure([{"type": "text", "text": f"output: {_PLACEHOLDER} end"}])
    assert as_block > placeholder * 50
    assert as_block >= len(_PAYLOAD) // 10


def test_image_block_with_text_sibling_is_priced_by_pixels_only(measure) -> None:
    plain_image = {"type": "image_url", "image_url": {"url": _SMALL_PNG_URL}}
    with_text_sibling = {**plain_image, "text": f"caption {_DATA_URL}"}

    assert measure([with_text_sibling]) == measure([plain_image])


def test_unknown_block_keeps_sanitized_placeholder_contract(measure) -> None:
    smuggled = measure([{"type": "video_frame", "data_url": _DATA_URL}])
    sanitized = measure([{"type": "video_frame", "data_url": _PLACEHOLDER}])
    assert smuggled == sanitized
    assert smuggled < len(_PAYLOAD) // 20


def test_native_counter_skips_encoding_for_pathological_text(tmp_path) -> None:
    counter = _build_native_counter(tmp_path)
    counter._tokenizer = MagicMock()
    pathological = "A" * 20_000

    started = time.perf_counter()
    count = counter.count(pathological)
    elapsed = time.perf_counter() - started

    assert count == estimate_tokens(pathological)
    counter._tokenizer.encode.assert_not_called()
    assert elapsed < 0.5


def test_native_counter_caches_exact_counts(tmp_path) -> None:
    counter = _build_native_counter(tmp_path)
    text = "hello world"
    first = counter.count(text)
    counter._tokenizer = MagicMock()

    assert counter.count(text) == first
    counter._tokenizer.encode.assert_not_called()
