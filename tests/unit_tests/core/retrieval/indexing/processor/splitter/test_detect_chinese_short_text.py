#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for GitCode #2685: short English text must not be classified as zh."""

import pytest

from openjiuwen.core.retrieval.indexing.processor.splitter.splitter import SentenceSplitter


@pytest.mark.parametrize("text", ["OK", "Hello.", "Hi there", "123456789", "   ", "?!"])
def test_short_non_chinese_text_is_en(text):
    """Below-threshold texts with zero CJK ideographs must classify as English."""
    assert SentenceSplitter._detect_chinese(text) == "en"


@pytest.mark.parametrize("text", ["中文", "你好", "Hello 中文", "Hi 中文!"])
def test_short_text_with_chinese_is_zh(text):
    """Short texts containing CJK ideographs must still classify as Chinese."""
    assert SentenceSplitter._detect_chinese(text) == "zh"
