# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for shared dict metadata filter translation."""

from openjiuwen.core.retrieval.utils.filter_expr import as_chroma_where, build_milvus_filter_expr


class TestAsChromaWhere:
    """Chroma where translation matches ChromaVectorStore semantics."""

    @staticmethod
    def test_empty_dict_returns_empty_where():
        assert as_chroma_where({}) == {}

    @staticmethod
    def test_scalar_and_sequence_values():
        assert as_chroma_where({"tenant": "a"}) == {"tenant": "a"}
        assert as_chroma_where({"tenant": ["a", "b"], "lang": "en"}) == {
            "$and": [{"tenant": {"$in": ["a", "b"]}}, {"lang": "en"}]
        }

    @staticmethod
    def test_operator_dict_passes_through():
        op = {"$and": [{"tenant": "a"}, {"lang": "en"}]}
        assert as_chroma_where(op) == op


class TestBuildMilvusFilterExpr:
    """Milvus boolean expression translation."""

    @staticmethod
    def test_empty_dict_returns_empty_string():
        assert build_milvus_filter_expr({}) == ""

    @staticmethod
    def test_scalar_values():
        assert build_milvus_filter_expr({"tenant": "a"}) == 'tenant == "a"'

    @staticmethod
    def test_sequence_value_is_membership_not_equality():
        assert build_milvus_filter_expr({"tenant": ["a", "b"]}) == 'tenant in ["a", "b"]'

    @staticmethod
    def test_none_value_is_null_check():
        assert build_milvus_filter_expr({"tenant": None}) == "tenant is null"

    @staticmethod
    def test_mixed_values():
        assert build_milvus_filter_expr({"tenant": ["a", "b"], "lang": "en", "n": 3}) == (
            'tenant in ["a", "b"] && lang == "en" && n == 3'
        )
