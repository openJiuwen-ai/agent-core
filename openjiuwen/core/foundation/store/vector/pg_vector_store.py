# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PostgreSQL + pgvector implementation of `BaseVectorStore`.

Integrates `PGVectorField` (`vector_fields/pg_fields.py`) with `BaseVectorStore` over
an async SQLAlchemy engine (`asyncpg`), enabling `LongTermMemory` and other
`BaseVectorStore` consumers to use PostgreSQL / pgvector directly.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, List, Optional, Union

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.store.base_vector_store import (
    BaseVectorStore,
    CollectionSchema,
    VectorSearchResult,
)
from openjiuwen.core.foundation.store.vector_fields.pg_fields import PGVectorField

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_METRIC_OPS: dict[str, tuple[str, str]] = {
    "cosine": ("<=>", "vector_cosine_ops"),
    "l2": ("<->", "vector_l2_ops"),
    "euclidean": ("<->", "vector_l2_ops"),
    "ip": ("<#>", "vector_ip_ops"),
    "dot": ("<#>", "vector_ip_ops"),
}


def _is_valid_positive_dim(dim: Any) -> bool:
    return not isinstance(dim, bool) and isinstance(dim, int) and dim > 0


def _validate_identifier(name: str, label: str) -> str:
    if not isinstance(name, str) or not _SAFE_IDENT_RE.fullmatch(name):
        raise build_error(
            StatusCode.STORE_VECTOR_SCHEMA_INVALID,
            error_msg=f"Invalid PostgreSQL identifier for {label}: {name!r}",
        )
    return name


def _validate_vector_type(vector_type: str) -> str:
    if not isinstance(vector_type, str) or not _SAFE_TYPE_RE.fullmatch(vector_type):
        raise build_error(
            StatusCode.STORE_VECTOR_SCHEMA_INVALID,
            error_msg=f"Invalid pgvector column type: {vector_type!r}",
        )
    return vector_type


def _format_vector_literal(vec: List[float]) -> str:
    return "[" + ",".join(f"{float(v):.8f}" for v in vec) + "]"


def _extract_vector(doc: Dict[str, Any], preferred_field: str = "embedding") -> List[float]:
    for key in (preferred_field, "embedding", "vector", "vec"):
        val = doc.get(key)
        if isinstance(val, list) and val:
            return [float(x) for x in val]
    return []


def build_index_ddl(
    *,
    schema_name: str,
    table_name: str,
    vector_column: str = "embedding",
    field_config: Optional[PGVectorField] = None,
    distance_metric: str = "cosine",
) -> str:
    """Build deterministic HNSW or IVFFlat pgvector CREATE INDEX DDL from PGVectorField."""
    _validate_identifier(schema_name, "schema_name")
    _validate_identifier(table_name, "table_name")
    _validate_identifier(vector_column, "vector_column")
    cfg = field_config or PGVectorField()
    metric = distance_metric.lower()
    if metric not in _METRIC_OPS:
        raise build_error(
            StatusCode.STORE_VECTOR_SCHEMA_INVALID,
            error_msg=f"Unsupported distance_metric: {distance_metric!r}",
        )
    _, opclass = _METRIC_OPS[metric]
    idx_name = f"idx_{table_name}_{vector_column}_{cfg.index_type}_{metric}"
    if cfg.index_type == "ivfflat":
        return (
            f"CREATE INDEX IF NOT EXISTS {idx_name} "
            f"ON {schema_name}.{table_name} USING ivfflat ({vector_column} {opclass}) "
            f"WITH (lists = {cfg.lists})"
        )
    return (
        f"CREATE INDEX IF NOT EXISTS {idx_name} "
        f"ON {schema_name}.{table_name} USING hnsw ({vector_column} {opclass}) "
        f"WITH (m = {cfg.m}, ef_construction = {cfg.ef_construction})"
    )


class PGVectorStore(BaseVectorStore):
    """Async PostgreSQL + pgvector implementation of openJiuwen `BaseVectorStore`.

    Supports `LongTermMemory.register_store(vector_store=...)` and
    `create_vector_store("pgvector", ...)` with configurable schema/extension
    namespaces (e.g., `vector` or `extensions.vector`), `PGVectorField` ANN index
    DDL (HNSW / IVFFlat), cosine/L2/inner-product distance scoring, and JSONB
    metadata filtering.

    Callers who pass `dsn` (rather than an externally managed `engine`) should
    invoke `await store.close()` when shutting down.
    """

    def __init__(
        self,
        *,
        engine: Optional[AsyncEngine] = None,
        dsn: Optional[str] = None,
        schema_name: str = "public",
        collections_table: str = "openjiuwen_vector_collections",
        vectors_table: str = "openjiuwen_memory_vectors",
        vector_type: str = "vector",
        distance_metric: str = "cosine",
        field_config: Optional[PGVectorField] = None,
    ) -> None:
        if engine is None and not dsn:
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg="PGVectorStore requires either an AsyncEngine or a dsn string",
            )
        self._schema = _validate_identifier(schema_name, "schema_name")
        self._collections_table = _validate_identifier(collections_table, "collections_table")
        self._vectors_table = _validate_identifier(vectors_table, "vectors_table")
        self._vector_type = _validate_vector_type(vector_type)
        self._metric = distance_metric.lower()
        if self._metric not in _METRIC_OPS:
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=f"Unsupported distance_metric: {distance_metric!r}",
            )
        self._field_config = field_config or PGVectorField()
        self._owns_engine = engine is None
        self._engine: AsyncEngine = engine or create_async_engine(dsn or "", pool_pre_ping=True)

    @property
    def fq_collections(self) -> str:
        return f"{self._schema}.{self._collections_table}"

    @property
    def fq_vectors(self) -> str:
        return f"{self._schema}.{self._vectors_table}"

    async def close(self) -> None:
        if self._owns_engine:
            await self._engine.dispose()

    async def ensure_tables(self, *, dim: Optional[int] = None) -> None:
        """Create metadata & vector tables (and ANN index when `dim` is given) idempotently."""
        if dim is not None and not _is_valid_positive_dim(dim):
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=f"Vector dimension must be a positive integer, got {dim!r}",
            )
        embedding_col = f"{self._vector_type}({dim})" if dim is not None else self._vector_type
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.fq_collections} (
                        collection_name TEXT PRIMARY KEY,
                        schema_json JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        metadata_json JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.fq_vectors} (
                        collection_name TEXT NOT NULL,
                        doc_id TEXT NOT NULL,
                        scope_id TEXT NOT NULL DEFAULT '',
                        user_id TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL DEFAULT '',
                        embedding {embedding_col} NOT NULL,
                        metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        PRIMARY KEY (collection_name, doc_id)
                    )
                    """
                )
            )
            if dim is not None:
                index_ddl = build_index_ddl(
                    schema_name=self._schema,
                    table_name=self._vectors_table,
                    field_config=self._field_config,
                    distance_metric=self._metric,
                )
                await conn.execute(text(index_ddl))

    @staticmethod
    def _extract_schema_dim(schema: CollectionSchema) -> Optional[int]:
        for field_def in schema.fields:
            if getattr(field_def.dtype, "value", str(field_def.dtype)) == "FLOAT_VECTOR":
                if field_def.dim is not None:
                    return int(field_def.dim)
        return None

    async def create_collection(
        self,
        collection_name: str,
        schema: Union[CollectionSchema, Dict[str, Any]],
        **kwargs: Any,
    ) -> None:
        parsed = schema if isinstance(schema, CollectionSchema) else CollectionSchema.from_dict(schema)
        schema_dim = self._extract_schema_dim(parsed)
        if schema_dim is None:
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=f"Collection schema for {collection_name!r} must define a FLOAT_VECTOR field with dim",
            )
        await self.ensure_tables(dim=schema_dim)
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    f"""
                    INSERT INTO {self.fq_collections} (collection_name, schema_json, updated_at)
                    VALUES (:name, cast(:schema as jsonb), now())
                    ON CONFLICT (collection_name) DO UPDATE
                      SET schema_json = excluded.schema_json, updated_at = now()
                    """
                ),
                {"name": collection_name, "schema": json.dumps(parsed.to_dict(), ensure_ascii=False)},
            )

    async def delete_collection(self, collection_name: str, **kwargs: Any) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                text(f"DELETE FROM {self.fq_vectors} WHERE collection_name = :name"),
                {"name": collection_name},
            )
            await conn.execute(
                text(f"DELETE FROM {self.fq_collections} WHERE collection_name = :name"),
                {"name": collection_name},
            )

    async def collection_exists(self, collection_name: str, **kwargs: Any) -> bool:
        try:
            async with self._engine.connect() as conn:
                row = await conn.execute(
                    text(f"SELECT 1 FROM {self.fq_collections} WHERE collection_name = :name"),
                    {"name": collection_name},
                )
                return row.first() is not None
        except Exception as exc:  # noqa: BLE001 — fresh DB before first create_collection
            msg = str(exc).lower()
            if "does not exist" in msg or "undefinedtable" in msg:
                return False
            raise

    async def get_schema(self, collection_name: str, **kwargs: Any) -> CollectionSchema:
        async with self._engine.connect() as conn:
            row = await conn.execute(
                text(f"SELECT schema_json FROM {self.fq_collections} WHERE collection_name = :name"),
                {"name": collection_name},
            )
            rec = row.first()
            if rec is None:
                raise ValueError(f"Collection not found: {collection_name}")
            raw = rec[0] if isinstance(rec[0], dict) else json.loads(rec[0])
            return CollectionSchema.from_dict(raw)

    async def add_docs(
        self,
        collection_name: str,
        docs: List[Dict[str, Any]],
        **kwargs: Any,
    ) -> None:
        if not docs:
            return
        async with self._engine.begin() as conn:
            for doc in docs:
                doc_id = str(doc.get("id") or uuid.uuid4())
                vec = _extract_vector(doc)
                if not vec:
                    raise build_error(
                        StatusCode.STORE_VECTOR_DOC_INVALID,
                        error_msg=f"Document '{doc_id}' must contain a non-empty vector field",
                    )
                content = str(doc.get("text") or doc.get("content") or "")
                meta = dict(doc.get("metadata") or {}) if isinstance(doc.get("metadata"), dict) else {}
                for k, v in doc.items():
                    if k not in ("id", "embedding", "vector", "vec", "text", "content", "metadata"):
                        meta[k] = v
                scope_id = str(doc.get("scope_id") or meta.get("scope_id") or "")
                user_id = str(doc.get("user_id") or meta.get("user_id") or "")
                await conn.execute(
                    text(
                        f"""
                        INSERT INTO {self.fq_vectors} (
                          collection_name, doc_id, scope_id, user_id,
                          content, embedding, metadata, updated_at
                        )
                        VALUES (
                          :col, :doc_id, :scope_id, :user_id,
                          :content, cast(:vec as {self._vector_type}),
                          cast(:meta as jsonb), now()
                        )
                        ON CONFLICT (collection_name, doc_id) DO UPDATE SET
                          scope_id = excluded.scope_id,
                          user_id = excluded.user_id,
                          content = excluded.content,
                          embedding = excluded.embedding,
                          metadata = excluded.metadata,
                          updated_at = now()
                        """
                    ),
                    {
                        "col": collection_name,
                        "doc_id": doc_id,
                        "scope_id": scope_id,
                        "user_id": user_id,
                        "content": content,
                        "vec": _format_vector_literal(vec),
                        "meta": json.dumps(meta, ensure_ascii=False, default=str),
                    },
                )

    def _build_filter_clause(
        self,
        collection_name: str,
        filters: Optional[Dict[str, Any]],
    ) -> tuple[str, Dict[str, Any]]:
        clauses = ["collection_name = :col"]
        params: Dict[str, Any] = {"col": collection_name}
        if filters:
            extra_meta: Dict[str, Any] = {}
            for k, v in filters.items():
                if k == "scope_id":
                    clauses.append("scope_id = :f_scope_id")
                    params["f_scope_id"] = str(v)
                elif k == "user_id":
                    clauses.append("user_id = :f_user_id")
                    params["f_user_id"] = str(v)
                else:
                    extra_meta[k] = v
            if extra_meta:
                clauses.append("metadata @> cast(:f_meta as jsonb)")
                params["f_meta"] = json.dumps(extra_meta, ensure_ascii=False, default=str)
        return " AND ".join(clauses), params

    async def search(
        self,
        collection_name: str,
        query_vector: List[float],
        vector_field: str,
        top_k: int = 5,
        filters: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> List[VectorSearchResult]:
        op, _ = _METRIC_OPS[self._metric]
        where_sql, params = self._build_filter_clause(collection_name, filters)
        params["qvec"] = _format_vector_literal(query_vector)
        params["top_k"] = int(top_k)

        if self._metric == "cosine":
            score_expr = f"1.0 - (embedding {op} cast(:qvec as {self._vector_type}))"
        elif self._metric in ("ip", "dot"):
            score_expr = f"-(embedding {op} cast(:qvec as {self._vector_type}))"
        else:
            score_expr = f"1.0 / (1.0 + (embedding {op} cast(:qvec as {self._vector_type})))"

        sql = (
            f"SELECT doc_id, scope_id, user_id, content, metadata, {score_expr} AS similarity "
            f"FROM {self.fq_vectors} "
            f"WHERE {where_sql} "
            f"ORDER BY embedding {op} cast(:qvec as {self._vector_type}) ASC "
            f"LIMIT :top_k"
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(text(sql), params)).fetchall()

        results: List[VectorSearchResult] = []
        for doc_id, scope_id, user_id, content, meta, sim in rows:
            meta_dict = meta if isinstance(meta, dict) else (json.loads(meta) if meta else {})
            results.append(
                VectorSearchResult(
                    score=float(sim or 0.0),
                    fields={
                        "id": doc_id,
                        "text": content,
                        "content": content,
                        "scope_id": scope_id,
                        "user_id": user_id,
                        "metadata": meta_dict,
                        **meta_dict,
                    },
                )
            )
        return results

    async def delete_docs_by_ids(
        self, collection_name: str, ids: List[str], **kwargs: Any
    ) -> None:
        if not ids:
            return
        async with self._engine.begin() as conn:
            await conn.execute(
                text(f"DELETE FROM {self.fq_vectors} WHERE collection_name = :col AND doc_id = ANY(:ids)"),
                {"col": collection_name, "ids": [str(x) for x in ids]},
            )

    async def delete_docs_by_filters(
        self, collection_name: str, filters: Dict[str, Any], **kwargs: Any
    ) -> None:
        if not filters:
            return
        where_sql, params = self._build_filter_clause(collection_name, filters)
        async with self._engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM {self.fq_vectors} WHERE {where_sql}"), params)

    async def list_collection_names(self) -> List[str]:
        async with self._engine.connect() as conn:
            rows = (await conn.execute(text(f"SELECT collection_name FROM {self.fq_collections}"))).fetchall()
            return [str(r[0]) for r in rows]

    async def update_schema(self, collection_name: str, operations: List[Any]) -> None:
        if not operations:
            return None
        raise build_error(
            StatusCode.STORE_VECTOR_SCHEMA_INVALID,
            error_msg=(
                f"PGVectorStore.update_schema does not support live schema migrations "
                f"for collection={collection_name!r} ({len(operations)} pending operation(s))"
            ),
        )

    async def update_collection_metadata(
        self, collection_name: str, metadata: Dict[str, Any]
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    f"""
                    INSERT INTO {self.fq_collections} (collection_name, metadata_json, updated_at)
                    VALUES (:name, cast(:meta as jsonb), now())
                    ON CONFLICT (collection_name) DO UPDATE
                      SET metadata_json = COALESCE({self.fq_collections}.metadata_json, '{{}}'::jsonb)
                                          || excluded.metadata_json,
                          updated_at = now()
                    """
                ),
                {"name": collection_name, "meta": json.dumps(metadata, ensure_ascii=False)},
            )

    async def get_collection_metadata(self, collection_name: str) -> Dict[str, Any]:
        async with self._engine.connect() as conn:
            row = await conn.execute(
                text(f"SELECT metadata_json FROM {self.fq_collections} WHERE collection_name = :name"),
                {"name": collection_name},
            )
            rec = row.first()
            if rec is None or rec[0] is None:
                return {}
            return rec[0] if isinstance(rec[0], dict) else json.loads(rec[0])
