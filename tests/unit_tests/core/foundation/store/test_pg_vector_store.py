# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for `PGVectorStore` (per-collection PostgreSQL + pgvector `BaseVectorStore`)."""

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
    build_collection_table_name,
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
    def __init__(
        self,
        log: list[tuple[str, Any]],
        rows: list[tuple[Any, ...]] | None = None,
        select_schema_rows: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self._log = log
        self._rows = rows or []
        self._select_schema_rows = select_schema_rows

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self._log.append((sql, params))
        if "SELECT schema_json" in sql:
            return _FakeResult(self._select_schema_rows or [])
        return _FakeResult(self._rows)


class _FakeAsyncEngine:
    def __init__(
        self,
        rows: list[tuple[Any, ...]] | None = None,
        select_schema_rows: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._rows = rows or []
        self._select_schema_rows = select_schema_rows
        self.disposed = False

    @asynccontextmanager
    async def begin(self):
        yield _FakeConn(self.executed, self._rows, self._select_schema_rows)

    @asynccontextmanager
    async def connect(self):
        yield _FakeConn(self.executed, self._rows, self._select_schema_rows)

    async def dispose(self) -> None:
        self.disposed = True


def test_build_collection_table_name_is_deterministic_safe_and_bounded() -> None:
    t1 = build_collection_table_name("ojv", "user:alice-2026/episodic_memory_very_long_identifier_name")
    t2 = build_collection_table_name("ojv", "user:alice-2026/episodic_memory_very_long_identifier_name")
    t3 = build_collection_table_name("ojv", "user:bob-2026/episodic_memory_very_long_identifier_name")
    assert t1 == t2
    assert t1 != t3
    assert len(t1) <= 63
    assert t1.startswith("ojv_")


def test_build_index_ddl_supports_hnsw_and_ivfflat_with_metric_suffix() -> None:
    hnsw = build_index_ddl(
        schema_name="private",
        table_name="ojv_mem_1234567890",
        field_config=PGVectorField(index_type="hnsw", m=24, ef_construction=128),
        distance_metric="cosine",
    )
    assert "idx_ojv_mem_1234567890_hnsw_cosine" in hnsw
    assert "USING hnsw (embedding vector_cosine_ops) WITH (m = 24, ef_construction = 128)" in hnsw

    ivf = build_index_ddl(
        schema_name="public",
        table_name="ojv_mem_abcdef1234",
        field_config=PGVectorField(index_type="ivfflat", lists=200),
        distance_metric="l2",
    )
    assert "idx_ojv_mem_abcdef1234_ivfflat_l2" in ivf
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
async def test_pg_vector_store_isolates_per_collection_tables_and_heterogeneous_dims() -> None:
    engine = _FakeAsyncEngine()
    store = PGVectorStore(
        engine=engine,  # type: ignore[arg-type]
        schema_name="private",
        vector_type="extensions.vector",
    )

    schema_768 = CollectionSchema()
    schema_768.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, is_primary=True))
    schema_768.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=768))

    schema_1024 = CollectionSchema()
    schema_1024.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, is_primary=True))
    schema_1024.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=1024))

    await store.create_collection("user_a_768", schema_768)
    await store.create_collection("user_b_1024", schema_1024)

    sqls = [sql for sql, _ in engine.executed]
    tbl_a = build_collection_table_name("ojv", "user_a_768")
    tbl_b = build_collection_table_name("ojv", "user_b_1024")
    assert tbl_a != tbl_b
    assert any(f"CREATE TABLE IF NOT EXISTS private.{tbl_a}" in s and "extensions.vector(768)" in s for s in sqls)
    assert any(f"CREATE TABLE IF NOT EXISTS private.{tbl_b}" in s and "extensions.vector(1024)" in s for s in sqls)
    assert any(f"ON private.{tbl_a} USING hnsw (embedding vector_cosine_ops)" in s for s in sqls)
    assert any(f"ON private.{tbl_b} USING hnsw (embedding vector_cosine_ops)" in s for s in sqls)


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

    tbl = build_collection_table_name("ojv", "user_memories")
    assert any(f"FROM private.{tbl}" in sql and "collection_name" not in sql for sql, _ in engine.executed)
    assert any("metadata @> cast(:f_meta as jsonb)" in sql for sql, _ in engine.executed)
    assert any("scope_id = :f_scope_id" in sql for sql, _ in engine.executed)

    await store.delete_docs_by_ids("user_memories", ["doc-1"])
    await store.delete_docs_by_filters("user_memories", {"user_id": "alice", "memory_type": "habit"})
    await store.update_collection_metadata("user_memories", {"version": 1})
    assert any("|| cast(:meta as jsonb)" in sql for sql, _ in engine.executed)
    # add_docs batches multiple docs in a single executemany call
    insert_calls = [params for sql, params in engine.executed if f"INSERT INTO private.{tbl}" in sql]
    assert len(insert_calls) == 1 and isinstance(insert_calls[0], list)

    await store.delete_collection("user_memories")
    assert any(f"DROP TABLE IF EXISTS private.{tbl}" in sql for sql, _ in engine.executed)
    assert any("DELETE FROM private.openjiuwen_vector_collections" in sql for sql, _ in engine.executed)


@pytest.mark.asyncio
async def test_pg_vector_store_reuses_per_collection_metric_for_l2_and_ip_search() -> None:
    engine = _FakeAsyncEngine(rows=[("doc-1", "", "", "text", {}, 0.8)])
    store = PGVectorStore(engine=engine, distance_metric="cosine")  # type: ignore[arg-type]

    schema = CollectionSchema()
    schema.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, is_primary=True))
    schema.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=4))

    await store.create_collection("col_l2", schema, distance_metric="l2")
    await store.search("col_l2", query_vector=[0.1, 0.2, 0.3, 0.4], vector_field="embedding")
    l2_sqls = [sql for sql, _ in engine.executed if "SELECT doc_id" in sql]
    assert any("<->" in s and "1.0 / (1.0 +" in s for s in l2_sqls)

    await store.create_collection("col_ip", schema, distance_metric="ip")
    await store.search("col_ip", query_vector=[0.1, 0.2, 0.3, 0.4], vector_field="embedding")
    ip_sqls = [sql for sql, _ in engine.executed if "SELECT doc_id" in sql]
    assert any("<#>" in s and "-(embedding <#>" in s for s in ip_sqls)


@pytest.mark.asyncio
async def test_pg_vector_store_rejects_dim_mismatch_and_missing_collection_metadata() -> None:
    existing_schema = {
        "fields": [
            {"name": "id", "type": "VARCHAR", "is_primary": True},
            {"name": "embedding", "type": "FLOAT_VECTOR", "dim": 768},
        ]
    }
    engine = _FakeAsyncEngine(rows=[], select_schema_rows=[(existing_schema, "cosine")])
    store = PGVectorStore(engine=engine)  # type: ignore[arg-type]

    new_schema_1024 = CollectionSchema()
    new_schema_1024.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, is_primary=True))
    new_schema_1024.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=1024))

    with pytest.raises(Exception):
        await store.create_collection("existing_col", new_schema_1024)

    with pytest.raises(ValueError, match="Collection not found"):
        await store.update_collection_metadata("nonexistent_col", {"k": "v"})


@pytest.mark.asyncio
async def test_pg_vector_store_rejects_invalid_inputs_and_nonempty_update_schema() -> None:
    engine = _FakeAsyncEngine()
    store = PGVectorStore(engine=engine)  # type: ignore[arg-type]

    with pytest.raises(Exception):
        await store.add_docs("user_memories", [{"id": "doc-no-vec", "text": "missing embedding"}])

    with pytest.raises(Exception):
        await store.search(
            "user_memories",
            query_vector=[0.1, 0.2],
            vector_field="embedding",
            top_k=True,  # type: ignore[arg-type]
        )

    assert await store.update_schema("user_memories", []) is None
    with pytest.raises(Exception):
        await store.update_schema("user_memories", [object()])


@pytest.mark.asyncio
async def test_pg_vector_store_handles_fresh_database_without_tables() -> None:
    class _MissingTableConn:
        async def execute(self, stmt, params=None):
            raise RuntimeError('relation "public.openjiuwen_vector_collections" does not exist')

    class _FreshEngine:
        @asynccontextmanager
        async def connect(self):
            yield _MissingTableConn()

    store = PGVectorStore(engine=_FreshEngine())  # type: ignore[arg-type]
    assert await store.collection_exists("brand_new") is False
    assert await store.list_collection_names() == []
