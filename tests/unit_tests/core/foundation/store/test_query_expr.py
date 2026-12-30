# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for query expression helpers (chain_filters)"""

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.store.query import base as query_expr


class TestChainFilters:
    def test_empty_input_returns_none(self):
        assert query_expr.chain_filters([]) is None

    def test_single_filter_returned_as_is(self):
        f1 = query_expr.eq("field_a", "v1")
        result = query_expr.chain_filters([f1])
        assert result is f1

    def test_multiple_filters_chain_with_and(self):
        f1 = query_expr.eq("field_a", "v1")
        f2 = query_expr.eq("field_b", "v2")
        f3 = query_expr.eq("field_c", "v3")
        result = query_expr.chain_filters([f1, f2, f3])
        # Left-associated AND tree: ((f1 & f2) & f3)
        assert result.operator == "and"
        assert result.right is f3
        assert result.left.operator == "and"
        assert result.left.left is f1
        assert result.left.right is f2

    def test_input_list_is_not_mutated(self):
        f1 = query_expr.eq("field_a", "v1")
        f2 = query_expr.eq("field_b", "v2")
        filters = [f1, f2]
        query_expr.chain_filters(filters)
        # Before the fix, pop(0) emptied the caller's list.
        assert len(filters) == 2
        assert filters[0] is f1
        assert filters[1] is f2

    def test_same_filter_list_can_be_chained_twice(self):
        filters = [query_expr.eq("field_a", "v1"), query_expr.eq("field_b", "v2")]
        first = query_expr.chain_filters(filters)
        # Before the fix, the second call returned None because pop(0) had drained the list.
        second = query_expr.chain_filters(filters)
        assert first is not None
        assert second is not None
        assert second.left is first.left
        assert second.right is first.right


class TestXorOperator:
    def test_xor_expands_into_or_and_not_and(self):
        a = query_expr.eq("field_a", 1)
        b = query_expr.eq("field_b", 2)

        expr = a ^ b

        assert expr.operator == "and"
        assert expr.left.operator == "or"
        assert expr.left.left is a
        assert expr.left.right is b
        assert expr.right.operator == "not"
        assert expr.right.left.operator == "and"

    def test_xor_renders_for_milvus(self):
        expr = query_expr.eq("field_a", 1) ^ query_expr.eq("field_b", 2)

        assert expr.to_expr("milvus") == (
            "((field_a == 1) or (field_b == 2)) and (not ((field_a == 1) and (field_b == 2)))"
        )

    def test_xor_is_rejected_by_chroma_instead_of_widening_the_match(self):
        expr = query_expr.eq("field_a", 1) ^ query_expr.eq("field_b", 2)

        with pytest.raises(BaseError, match="does not support logical negation"):
            expr.to_expr("chroma")
