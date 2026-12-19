# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for query expression helpers (chain_filters)"""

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


class TestSanitizeStr:
    def test_escapes_quotes(self):
        assert query_expr.QueryExpr.sanitize_str('say "hi"') == r'"say \"hi\""'

    def test_escapes_trailing_backslash(self):
        assert query_expr.QueryExpr.sanitize_str("C:\\temp\\") == r'"C:\\temp\\"'

    def test_escapes_backslash_before_quote_preventing_breakout(self):
        payload = 'victim\\" or true or x == "'
        sanitized = query_expr.QueryExpr.sanitize_str(payload)
        assert sanitized == r'"victim\\\" or true or x == \""'
        # Verify milvus expression keeps payload safely inside a single string literal
        expr = query_expr.eq("user_id", payload).to_expr("milvus")
        assert expr == f"user_id == {sanitized}"
