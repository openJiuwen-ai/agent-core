# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Backward-compatibility shim re-exporting ``processor.compressor.recall.bm25``."""

from openjiuwen.core.context_engine.processor.compressor.recall.bm25 import (
    BM25Index,
    normalize_markdown,
    rank_bm25,
    tokenize,
)

__all__ = [
    "BM25Index",
    "normalize_markdown",
    "rank_bm25",
    "tokenize",
]
