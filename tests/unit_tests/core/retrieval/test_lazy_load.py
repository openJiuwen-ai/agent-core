# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""
Unit tests for lazy loading isolation in openjiuwen.core.retrieval.lazy_load
"""

import importlib
import sys
from unittest.mock import patch

lazy_mod = importlib.import_module("openjiuwen.core.retrieval.lazy_load")


class TestRetrievalLazyLoad:
    """Verify heavy optional providers are isolated in lazy_load buckets."""

    @staticmethod
    def test_load_openai_does_not_require_dashscope():
        """Loading OpenAI/vLLM embeddings must not eagerly import dashscope."""
        keys = ("OpenAIEmbedding", "VLLMEmbedding", "parse_base64_embedding", "DashscopeEmbedding")
        saved_cache = {k: lazy_mod._LAZY_IMPORT_CACHE.get(k) for k in keys}
        dashscope_mod_name = "openjiuwen.core.retrieval.embedding.dashscope_embedding"
        saved_dashscope_mod = sys.modules.pop(dashscope_mod_name, None)

        try:
            for k in keys:
                lazy_mod._LAZY_IMPORT_CACHE[k] = None

            with patch.dict(sys.modules, {"dashscope": None}):
                openai_cls = lazy_mod.lazy_load("OpenAIEmbedding")
                vllm_cls = lazy_mod.lazy_load("VLLMEmbedding")
                parse_fn = lazy_mod.lazy_load("parse_base64_embedding")

            assert openai_cls is not None
            assert openai_cls.__name__ == "OpenAIEmbedding"
            assert vllm_cls is not None
            assert vllm_cls.__name__ == "VLLMEmbedding"
            assert callable(parse_fn)
            assert lazy_mod._LAZY_IMPORT_CACHE["DashscopeEmbedding"] is None
            assert dashscope_mod_name not in sys.modules
        finally:
            lazy_mod._LAZY_IMPORT_CACHE.update(saved_cache)
            if saved_dashscope_mod is not None:
                sys.modules[dashscope_mod_name] = saved_dashscope_mod

    @staticmethod
    def test_load_dashscope_on_demand():
        """DashscopeEmbedding remains lazily loadable on demand."""
        assert "DashscopeEmbedding" in lazy_mod._LAZY_ATTRIBUTES
        saved = lazy_mod._LAZY_IMPORT_CACHE.get("DashscopeEmbedding")
        try:
            lazy_mod._LAZY_IMPORT_CACHE["DashscopeEmbedding"] = None
            cls = lazy_mod.lazy_load("DashscopeEmbedding")
            assert cls is not None
            assert cls.__name__ == "DashscopeEmbedding"
        finally:
            lazy_mod._LAZY_IMPORT_CACHE["DashscopeEmbedding"] = saved

    @staticmethod
    def test_unknown_attribute_returns_none():
        assert lazy_mod.lazy_load("NonExistentRetrievalSymbol") is None
