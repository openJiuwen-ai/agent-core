# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for `PGVectorStore` (PostgreSQL + pgvector `BaseVectorStore`)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from openjiuwen.core.foundation.store.base_vector_store import (
    BaseVectorStore,
    CollectionSchema,
    FieldSchema,
    VectorDataType,
)
from openjiuwen.core.foundation.store.vector.pg_vector_store import (
    PGVectorStore,
    build_index_ddl,
)
from openjiuwen.core.foundation.store.vector_fields.pg_fields import PGVectorField


class _FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self._rows = rows or []

    def first(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, log: list[tuple[str, dict]], rows: list[tuple[Any, ...]] | None = None) -> None:
        self._log = log
        self._rows = rows or []

    async def execute(self, stmt, params=None):
        self._log.append((str(stmt), dict(params or {})))
        return _FakeResult(self._rows)


class _FakeAsyncEngine:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.executed: list[tuple[str, dict]] = []
        self._rows = rows or []
        self.disposed = False

    @asynccontextmanager
    async def begin(self):
        yield _FakeConn(self.executed, self._rows)

    @asynccontextmanager
    async def connect(self):
        yield _FakeConn(self.executed, self._rows)

    async def dispose(self) -> None:
        self.disposed = True


def test_build_index_ddl_supports_hnsw_and_ivfflat() -> None:
    hnsw = build_index_ddl(
        schema_name="private",
        table_name="openjiuwen_memory_vectors",
        field_config=PGVectorField(index_type="hnsw", m=24, ef_construction=128),
        distance_metric="cosine",
    )
    assert "idx_openjiuwen_memory_vectors_embedding_hnsw_cosine" in hnsw
    assert "USING hnsw (embedding vector_cosine_ops) WITH (m = 24, ef_construction = 128)" in hnsw

    ivf = build_index_ddl(
        schema_name="public",
        table_name="mem_vecs",
        field_config=PGVectorField(index_type="ivfflat", lists=200),
        distance_metric="l2",
    )
    assert "idx_mem_vecs_embedding_ivfflat_l2" in ivf
    assert "USING ivfflat (embedding vector_l2_ops) WITH (lists = 200)" in ivf


def test_pg_vector_store_validates_identifiers_and_metrics() -> None:
    engine = _FakeAsyncEngine()
    with pytest.raises(Exception):
        PGVectorStore(engine=engine, schema_name="public; DROP TABLE users;--")  # type: ignore[arg-type]
    with pytest.raises(Exception):
        PGVectorStore(engine=engine, vector_type="vector; DROP TABLE x")  # type: ignore[arg-type]
    with pytest.raises(Exception):
        PGVectorStore(engine=engine, distance_metric="manhattan")  # type: ignore[arg-type]
    with pytest.raises(Exception):
        PGVectorStore()


@pytest.mark.asyncio
async def test_pg_vector_store_ensure_tables_and_rejects_bool_dim() -> None:
    engine = _FakeAsyncEngine()
    store = PGVectorStore(
        engine=engine,  # type: ignore[arg-type]
        schema_name="private",
        vector_type="extensions.vector",
    )
    with pytest.raises(Exception):
        await store.ensure_tables(dim=True)  # type: ignore[arg-type]

    await store.ensure_tables(dim=1024)
    sqls = [sql for sql, _ in engine.executed]
    assert any("CREATE TABLE IF NOT EXISTS private.openjiuwen_vector_collections" in s for s in sqls)
    assert any("embedding extensions.vector(1024)" in s for s in sqls)
    assert any("USING hnsw (embedding vector_cosine_ops)" in s for s in sqls)


@pytest.mark.asyncio
async def test_pg_vector_store_crud_and_filtered_search() -> None:
    engine = _FakeAsyncEngine(
        rows=[("doc-1", "personal", "alice", "weekly running habit", {"memory_type": "habit"}, 0.94)]
    )
    store = PGVectorStore(
        engine=engine,  # type: ignore[arg-type]
        schema_name="private",
        vector_type="extensions.vector",
    )
    assert isinstance(store, BaseVectorStore)

    schema = CollectionSchema()
    schema.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, is_primary=True))
    schema.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=4))

    await store.create_collection("user_memories", schema)
    assert await store.collection_exists("user_memories") is True

    await store.add_docs(
        "user_memories",
        [
            {
                "id": "doc-1",
                "scope_id": "personal",
                "user_id": "alice",
                "text": "weekly running habit",
                "embedding": [0.1, 0.2, 0.3, 0.4],
                "memory_type": "habit",
            }
        ],
    )
    hits = await store.search(
        "user_memories",
        query_vector=[0.1, 0.2, 0.3, 0.4],
        vector_field="embedding",
        top_k=3,
        filters={"scope_id": "personal", "user_id": "alice", "memory_type": "habit"},
    )
    assert len(hits) == 1
    assert hits[0].score == pytest.approx(0.94)
    assert hits[0].fields["content"] == "weekly running habit"
    assert any("metadata @> cast(:f_meta as jsonb)" in sql for sql, _ in engine.executed)
    assert any("scope_id = :f_scope_id" in sql for sql, _ in engine.executed)

    await store.delete_docs_by_ids("user_memories", ["doc-1"])
    await store.delete_docs_by_filters("user_memories", {"user_id": "alice", "memory_type": "habit"})
    await store.update_collection_metadata("user_memories", {"version": 1})
    assert any("|| excluded.metadata_json" in sql for sql, _ in engine.executed)
    assert any("embedding extensions.vector(4)" in sql for sql, _ in engine.executed)
    await store.delete_collection("user_memories")
    assert any("DELETE FROM private.openjiuwen_memory_vectors" in sql for sql, _ in engine.executed)
    assert any("DELETE FROM private.openjiuwen_vector_collections" in sql for sql, _ in engine.executed)


@pytest.mark.asyncio
async def test_pg_vector_store_rejects_missing_vector_and_nonempty_update_schema() -> None:
    engine = _FakeAsyncEngine()
    store = PGVectorStore(engine=engine)  # type: ignore[arg-type]

    # Missing vector in add_docs must raise STORE_VECTOR_DOC_INVALID instead of silently dropping
    with pytest.raises(Exception):
        await store.add_docs("user_memories", [{"id": "doc-no-vec", "text": "missing embedding"}])

    # Empty update_schema is a no-op; non-empty operations must raise so migrator never advances schema_version
    assert await store.update_schema("user_memories", []) is None
    with pytest.raises(Exception):
        await store.update_schema("user_memories", [object()])


@pytest.mark.asyncio
async def test_pg_vector_store_collection_exists_returns_false_on_fresh_database() -> None:
    class _MissingTableConn:
        async def execute(self, stmt, params=None):
            raise RuntimeError('relation "public.openjiuwen_vector_collections" does not exist')

    class _FreshEngine:
        @asynccontextmanager
        async def connect(self):
            yield _MissingTableConn()

    store = PGVectorStore(engine=_FreshEngine())  # type: ignore[arg-type]
    assert await store.collection_exists("brand_new") is False
