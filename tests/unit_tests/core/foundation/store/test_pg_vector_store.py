# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for `PGVectorStore` (per-collection PostgreSQL + pgvector `BaseVectorStore`)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.store.base_vector_store import (
    BaseVectorStore,
    CollectionSchema,
    FieldSchema,
    VectorDataType,
)
from openjiuwen.core.foundation.store.vector.pg_vector_store import (
    PGVectorStore,
    build_collection_table_name,
    build_filter_index_ddl,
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


def test_build_index_and_filter_ddl_support_hnsw_ivfflat_and_btree() -> None:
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

    btree = build_filter_index_ddl(schema_name="private", table_name="ojv_mem_1234567890")
    assert "ON private.ojv_mem_1234567890 (scope_id, user_id)" in btree


def test_pg_vector_store_validates_identifiers_and_metrics_with_status_codes() -> None:
    engine = _FakeAsyncEngine()
    for bad_kwargs in (
        {"engine": engine, "schema_name": "public; DROP TABLE users;--"},
        {"engine": engine, "vector_type": "vector; DROP TABLE x"},
        {"engine": engine, "distance_metric": "manhattan"},
        {},
    ):
        with pytest.raises(BaseError) as exc_info:
            PGVectorStore(**bad_kwargs)  # type: ignore[arg-type]
        assert exc_info.value.code == StatusCode.STORE_VECTOR_SCHEMA_INVALID.code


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
    assert any(f"ON private.{tbl_a} (scope_id, user_id)" in s for s in sqls)
    assert any(f"ON private.{tbl_b} USING hnsw (embedding vector_cosine_ops)" in s for s in sqls)


@pytest.mark.asyncio
async def test_pg_vector_store_honors_custom_primary_and_vector_fields_and_normalizes_scores() -> None:
    # Cosine distance 0.5 -> normalized similarity (2.0 - 0.5) / 2.0 = 0.75 (matches Gauss/Milvus/Chroma)
    # Include colliding keys in metadata to verify canonical column values always win over meta_dict
    spoofed_meta = {
        "id": "wrong-id-in-meta",
        "mem_pk": "wrong-pk-in-meta",
        "text": "wrong-text",
        "content": "wrong-content",
        "scope_id": "wrong-scope",
        "user_id": "wrong-user",
        "metadata": "wrong-meta",
        "memory_type": "habit",
    }
    engine = _FakeAsyncEngine(
        rows=[("pk-1", "personal", "alice", "weekly running habit", spoofed_meta, 0.5)]
    )
    store = PGVectorStore(
        engine=engine,  # type: ignore[arg-type]
        schema_name="private",
        vector_type="extensions.vector",
    )
    assert isinstance(store, BaseVectorStore)

    schema = CollectionSchema()
    schema.add_field(FieldSchema(name="mem_pk", dtype=VectorDataType.VARCHAR, is_primary=True))
    schema.add_field(FieldSchema(name="dense_vec", dtype=VectorDataType.FLOAT_VECTOR, dim=4))

    await store.create_collection("user_memories", schema)
    assert await store.collection_exists("user_memories") is True

    await store.add_docs(
        "user_memories",
        [
            {
                "mem_pk": "pk-1",
                "scope_id": "personal",
                "user_id": "alice",
                "text": "weekly running habit",
                "dense_vec": [0.1, 0.2, 0.3, 0.4],
                "memory_type": "habit",
            }
        ],
    )
    hits = await store.search(
        "user_memories",
        query_vector=[0.1, 0.2, 0.3, 0.4],
        vector_field="dense_vec",
        top_k=3,
        filters={"scope_id": "personal", "user_id": "alice", "memory_type": "habit"},
    )
    assert len(hits) == 1
    assert hits[0].score == pytest.approx(0.75)
    assert hits[0].fields["id"] == "pk-1"
    assert hits[0].fields["mem_pk"] == "pk-1"
    assert hits[0].fields["text"] == "weekly running habit"
    assert hits[0].fields["content"] == "weekly running habit"
    assert hits[0].fields["scope_id"] == "personal"
    assert hits[0].fields["user_id"] == "alice"
    assert hits[0].fields["memory_type"] == "habit"
    assert hits[0].fields["metadata"] == spoofed_meta

    # Mismatched vector_field in search must fail explicitly with STORE_VECTOR_SCHEMA_INVALID
    with pytest.raises(BaseError) as exc_info:
        await store.search("user_memories", query_vector=[0.1, 0.2, 0.3, 0.4], vector_field="wrong_vec")
    assert exc_info.value.code == StatusCode.STORE_VECTOR_SCHEMA_INVALID.code

    tbl = build_collection_table_name("ojv", "user_memories")
    assert any(f"FROM private.{tbl}" in sql and "collection_name" not in sql for sql, _ in engine.executed)
    assert any("metadata @> cast(:f_meta as jsonb)" in sql for sql, _ in engine.executed)
    assert any("scope_id = :f_scope_id" in sql for sql, _ in engine.executed)

    await store.delete_docs_by_ids("user_memories", ["pk-1"])
    await store.delete_docs_by_filters("user_memories", {"user_id": "alice", "memory_type": "habit"})
    await store.update_collection_metadata("user_memories", {"version": 1})
    assert any("|| cast(:meta as jsonb)" in sql for sql, _ in engine.executed)

    insert_calls = [params for sql, params in engine.executed if f"INSERT INTO private.{tbl}" in sql]
    assert len(insert_calls) == 1 and isinstance(insert_calls[0], list)

    await store.delete_collection("user_memories")
    assert any(f"DROP TABLE IF EXISTS private.{tbl}" in sql for sql, _ in engine.executed)
    assert any("DELETE FROM private.openjiuwen_vector_collections" in sql for sql, _ in engine.executed)


@pytest.mark.asyncio
async def test_pg_vector_store_reuses_per_collection_metric_and_normalizes_l2_and_ip() -> None:
    schema = CollectionSchema()
    schema.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, is_primary=True))
    schema.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=4))

    # L2 distance 1.0 -> squared L2 = 1.0 -> convert_l2_squared(1.0) = (4 - 1) / 4 = 0.75
    engine_l2 = _FakeAsyncEngine(rows=[("doc-1", "", "", "text", {}, 1.0)])
    store_l2 = PGVectorStore(engine=engine_l2, distance_metric="cosine")  # type: ignore[arg-type]
    await store_l2.create_collection("col_l2", schema, distance_metric="l2")
    l2_hits = await store_l2.search("col_l2", query_vector=[0.1, 0.2, 0.3, 0.4], vector_field="embedding")
    assert l2_hits[0].score == pytest.approx(0.75)
    assert any("<->" in sql for sql, _ in engine_l2.executed if "SELECT doc_id" in sql)

    # IP raw pgvector <#> = -0.5 -> dot = 0.5 -> convert_ip_similarity(0.5) = (0.5 + 1) / 2 = 0.75
    engine_ip = _FakeAsyncEngine(rows=[("doc-1", "", "", "text", {}, -0.5)])
    store_ip = PGVectorStore(engine=engine_ip, distance_metric="cosine")  # type: ignore[arg-type]
    await store_ip.create_collection("col_ip", schema, distance_metric="ip")
    ip_hits = await store_ip.search("col_ip", query_vector=[0.1, 0.2, 0.3, 0.4], vector_field="embedding")
    assert ip_hits[0].score == pytest.approx(0.75)
    assert any("<#>" in sql for sql, _ in engine_ip.executed if "SELECT doc_id" in sql)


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

    with pytest.raises(BaseError) as exc_info:
        await store.create_collection("existing_col", new_schema_1024)
    assert exc_info.value.code == StatusCode.STORE_VECTOR_SCHEMA_INVALID.code

    same_dim_schema = CollectionSchema()
    same_dim_schema.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, is_primary=True))
    same_dim_schema.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=768))

    metric_engine = _FakeAsyncEngine(rows=[], select_schema_rows=[(existing_schema, "cosine")])
    metric_store = PGVectorStore(engine=metric_engine)  # type: ignore[arg-type]
    with pytest.raises(BaseError) as metric_exc:
        await metric_store.create_collection("existing_col", same_dim_schema, distance_metric="l2")
    assert metric_exc.value.code == StatusCode.STORE_VECTOR_SCHEMA_INVALID.code
    assert not any("CREATE INDEX" in sql for sql, _ in metric_engine.executed)
    assert not any("INSERT INTO" in sql for sql, _ in metric_engine.executed)

    await metric_store.create_collection("existing_col", same_dim_schema, distance_metric="COSINE")
    assert any("ON CONFLICT (collection_name) DO UPDATE" in sql for sql, _ in metric_engine.executed)
    assert not any("distance_metric = excluded.distance_metric" in sql for sql, _ in metric_engine.executed)

    with pytest.raises(ValueError, match="Collection not found"):
        await store.update_collection_metadata("nonexistent_col", {"k": "v"})


@pytest.mark.asyncio
async def test_pg_vector_store_rejects_invalid_docs_top_k_and_nonempty_update_schema() -> None:
    engine = _FakeAsyncEngine()
    store = PGVectorStore(engine=engine)  # type: ignore[arg-type]

    with pytest.raises(BaseError) as missing_pk:
        await store.add_docs("user_memories", [{"embedding": [0.1, 0.2]}])
    assert missing_pk.value.code == StatusCode.STORE_VECTOR_DOC_INVALID.code

    with pytest.raises(BaseError) as missing_vec:
        await store.add_docs("user_memories", [{"id": "doc-no-vec", "text": "missing embedding"}])
    assert missing_vec.value.code == StatusCode.STORE_VECTOR_DOC_INVALID.code

    with pytest.raises(BaseError) as bool_top_k:
        await store.search(
            "user_memories",
            query_vector=[0.1, 0.2],
            vector_field="embedding",
            top_k=True,  # type: ignore[arg-type]
        )
    assert bool_top_k.value.code == StatusCode.STORE_VECTOR_SCHEMA_INVALID.code

    assert await store.update_schema("user_memories", []) is None
    with pytest.raises(BaseError) as unsupported_mig:
        await store.update_schema("user_memories", [object()])
    assert unsupported_mig.value.code == StatusCode.STORE_VECTOR_SCHEMA_INVALID.code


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
