# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared translation of plain dict metadata filters for retrieval backends.

Both the initial vector store queries and GraphRetriever chunk backfill use
these helpers so a dict filter has the same meaning on every path:

- scalar ``key: value`` -> equality;
- sequence ``key: [...]`` -> membership (``key in [...]`` for Milvus,
  ``{"key": {"$in": [...]}}`` for Chroma);
- ``key: None`` -> ``key is null`` for Milvus.
"""

from openjiuwen.core.foundation.store.query import QueryExpr


def as_chroma_where(filters: dict) -> dict:
    """Translate a dict filter into a Chroma ``where`` clause."""
    if not filters:
        return {}
    if any(str(key).startswith("$") for key in filters):
        return dict(filters)
    clauses = [
        {str(key): {"$in": list(value)} if isinstance(value, (list, tuple, set)) else value}
        for key, value in filters.items()
    ]
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


def build_milvus_filter_expr(filters: dict) -> str:
    """Translate a dict filter into a Milvus boolean filter expression."""
    if not filters:
        return ""
    parts = []
    for key, value in filters.items():
        if isinstance(value, (list, tuple, set)) and not str(key).startswith("$"):
            items = ", ".join(QueryExpr.sanitize_str(v) if isinstance(v, str) else str(v) for v in value)
            parts.append(f"{key} in [{items}]")
        elif isinstance(value, str):
            parts.append(f"{key} == {QueryExpr.sanitize_str(value)}")
        elif value is None:
            parts.append(f"{key} is null")
        else:
            parts.append(f"{key} == {value}")
    return " && ".join(parts)
