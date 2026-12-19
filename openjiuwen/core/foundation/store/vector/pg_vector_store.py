# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PostgreSQL + pgvector implementation of `BaseVectorStore`.

Integrates `PGVectorField` (`vector_fields/pg_fields.py`) with `BaseVectorStore` over
an async SQLAlchemy engine (`asyncpg`), enabling `LongTermMemory` and other
`BaseVectorStore` consumers to use PostgreSQL / pgvector directly.

Storage architecture:
- One metadata registry table (`{schema}.{collections_table}`) tracks each collection's
  schema, distance metric, physical table name, and JSONB metadata.
- Each collection owns a dedicated vector table (`{schema}.{col_table}`) with an exact
  `{vector_type}({dim})` column derived from its `CollectionSchema`, a dedicated
  HNSW/IVFFlat ANN index, and a B-tree index on `(scope_id, user_id)`.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Union

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import store_logger
from openjiuwen.core.foundation.store.base_vector_store import (
    BaseVectorStore,
    CollectionSchema,
    VectorSearchResult,
)
from openjiuwen.core.foundation.store.vector.utils import (
    convert_cosine_distance,
    convert_ip_similarity,
    convert_l2_squared,
)
from openjiuwen.core.foundation.store.vector_fields.pg_fields import PGVectorField

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_PG_MAX_IDENT_LEN = 63
_METRIC_OPS: dict[str, tuple[str, str]] = {
    "cosine": ("<=>", "vector_cosine_ops"),
    "l2": ("<->", "vector_l2_ops"),
    "euclidean": ("<->", "vector_l2_ops"),
    "ip": ("<#>", "vector_ip_ops"),
    "dot": ("<#>", "vector_ip_ops"),
}


@dataclass(frozen=True)
class _CollectionMeta:
    primary_field: str = "id"
    auto_id: bool = False
    vector_field: str = "embedding"
    dim: Optional[int] = None
    distance_metric: str = "cosine"


def _is_valid_positive_int(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, int) and val > 0


def _is_missing_relation_or_column(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "does not exist" in msg
        or "undefinedtable" in msg
        or "undefinedcolumn" in msg
    )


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


def _normalize_distance_score(metric: str, raw_distance: float) -> float:
    """Convert raw pgvector operator distance to normalized similarity in [0, 1]."""
    dist = float(raw_distance)
    if metric == "cosine":
        # pgvector <=> returns cosine distance in [0, 2]
        return max(0.0, min(1.0, convert_cosine_distance(dist)))
    if metric in ("ip", "dot"):
        # pgvector <#> returns negative inner product -(a . b)
        return convert_ip_similarity(-dist)
    # pgvector <-> returns Euclidean L2 distance ||a - b||_2; utils expects squared L2
    return convert_l2_squared(dist * dist)


def _extract_schema_fields(schema: CollectionSchema) -> tuple[str, bool, Optional[str], Optional[int]]:
    primary_field = "id"
    auto_id = False
    vector_field: Optional[str] = None
    dim: Optional[int] = None
    for field_def in schema.fields:
        if field_def.is_primary:
            primary_field = field_def.name
            auto_id = bool(field_def.auto_id)
        if getattr(field_def.dtype, "value", str(field_def.dtype)) == "FLOAT_VECTOR":
            vector_field = field_def.name
            if field_def.dim is not None:
                dim = int(field_def.dim)
    return primary_field, auto_id, vector_field, dim


def _safe_index_name(base_name: str, fallback_seed: str) -> str:
    if len(base_name) <= _PG_MAX_IDENT_LEN:
        return base_name
    idx_hash = hashlib.sha256(fallback_seed.encode("utf-8")).hexdigest()[:12]
    return f"idx_ojv_{idx_hash}"


def build_collection_table_name(prefix: str, collection_name: str) -> str:
    """Derive a deterministic, SQL-safe, <=63-byte PostgreSQL table name per collection."""
    _validate_identifier(prefix, "table_prefix")
    if not isinstance(collection_name, str) or not collection_name.strip():
        raise build_error(
            StatusCode.STORE_VECTOR_SCHEMA_INVALID,
            error_msg="collection_name must be a non-empty string",
        )
    digest = hashlib.sha256(collection_name.encode("utf-8")).hexdigest()[:10]
    slug = _SLUG_RE.sub("_", collection_name.lower()).strip("_") or "col"
    max_table_len = 36
    fixed_len = len(prefix) + 1 + len(digest) + 1
    avail_slug = max(1, max_table_len - fixed_len)
    candidate = f"{prefix}_{slug[:avail_slug]}_{digest}"
    if len(candidate) > _PG_MAX_IDENT_LEN:
        candidate = f"ojv_{digest}"
    return _validate_identifier(candidate, "collection_table")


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
    idx_name = _safe_index_name(
        f"idx_{table_name}_{cfg.index_type}_{metric}",
        f"{table_name}:{vector_column}:{cfg.index_type}:{metric}",
    )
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


def _validate_existing_collection(
    collection_name: str,
    existing: Any,
    schema_dim: int,
    metric: str,
) -> None:
    """Reject incompatible dim or distance_metric on an existing collection."""
    if existing is None:
        return
    if existing[0]:
        raw_existing = existing[0] if isinstance(existing[0], dict) else json.loads(existing[0])
        _, _, _, existing_dim = _extract_schema_fields(CollectionSchema.from_dict(raw_existing))
        if existing_dim is not None and existing_dim != schema_dim:
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=(
                    f"Collection {collection_name!r} already exists with dim={existing_dim}; "
                    f"cannot recreate with dim={schema_dim}"
                ),
            )
    existing_metric = str(existing[1]).strip().lower() if len(existing) > 1 and existing[1] else None
    if existing_metric and existing_metric != metric:
        raise build_error(
            StatusCode.STORE_VECTOR_SCHEMA_INVALID,
            error_msg=(
                f"Collection {collection_name!r} already exists with "
                f"distance_metric={existing_metric!r}; cannot recreate with distance_metric={metric!r}"
            ),
        )


def build_filter_index_ddl(*, schema_name: str, table_name: str) -> str:
    """Build B-tree index DDL on `(scope_id, user_id)` for filtered search and deletes."""
    _validate_identifier(schema_name, "schema_name")
    _validate_identifier(table_name, "table_name")
    idx_name = _safe_index_name(
        f"idx_{table_name}_scope_user",
        f"{table_name}:scope_id:user_id",
    )
    return (
        f"CREATE INDEX IF NOT EXISTS {idx_name} "
        f"ON {schema_name}.{table_name} (scope_id, user_id)"
    )


class PGVectorStore(BaseVectorStore):
    """Async PostgreSQL + pgvector implementation of openJiuwen `BaseVectorStore`.

    Each collection is isolated in its own physical PostgreSQL table with an exact
    `{vector_type}({dim})` column, a dedicated HNSW/IVFFlat ANN index, and a B-tree
    filter index on `(scope_id, user_id)`. Similarity scores are normalized to `[0, 1]`
    via `openjiuwen.core.foundation.store.vector.utils`, matching sibling backends.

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
        table_prefix: str = "ojv",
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
        self._table_prefix = _validate_identifier(table_prefix, "table_prefix")
        self._vector_type = _validate_vector_type(vector_type)
        self._metric = distance_metric.lower()
        if self._metric not in _METRIC_OPS:
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=f"Unsupported distance_metric: {distance_metric!r}",
            )
        self._field_config = field_config or PGVectorField()
        self._collection_meta: Dict[str, _CollectionMeta] = {}
        self._owns_engine = engine is None
        self._engine: AsyncEngine = engine or create_async_engine(dsn or "", pool_pre_ping=True)

    @property
    def fq_collections(self) -> str:
        return f"{self._schema}.{self._collections_table}"

    def _fq_collection_table(self, collection_name: str) -> tuple[str, str]:
        table_name = build_collection_table_name(self._table_prefix, collection_name)
        return table_name, f"{self._schema}.{table_name}"

    async def close(self) -> None:
        if self._owns_engine:
            await self._engine.dispose()

    async def _ensure_registry_table(self, conn: Any) -> None:
        await conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {self.fq_collections} (
                    collection_name TEXT PRIMARY KEY,
                    table_name TEXT NOT NULL DEFAULT '',
                    distance_metric TEXT NOT NULL DEFAULT 'cosine',
                    schema_json JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    metadata_json JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )

    async def _resolve_collection_meta(self, collection_name: str, conn: Any) -> _CollectionMeta:
        cached = self._collection_meta.get(collection_name)
        if cached is not None:
            return cached
        try:
            row = await conn.execute(
                text(
                    f"SELECT schema_json, distance_metric FROM {self.fq_collections} "
                    "WHERE collection_name = :name"
                ),
                {"name": collection_name},
            )
            rec = row.first()
        except Exception as exc:  # noqa: BLE001 — degrade only when registry table/column is missing
            if _is_missing_relation_or_column(exc):
                store_logger.warning(
                    "Registry table/column missing for collection %r; falling back to default metadata: %s",
                    collection_name,
                    exc,
                )
                return _CollectionMeta(distance_metric=self._metric)
            raise

        if rec is None:
            return _CollectionMeta(distance_metric=self._metric)

        raw_schema = rec[0]
        raw_metric = rec[1] if len(rec) > 1 else None
        is_known_metric = isinstance(raw_metric, str) and raw_metric.lower() in _METRIC_OPS
        metric = raw_metric.lower() if is_known_metric else self._metric
        primary_field, auto_id, vec_field, dim = "id", False, "embedding", None
        if raw_schema:
            parsed_dict = raw_schema if isinstance(raw_schema, dict) else json.loads(raw_schema)
            primary_field, auto_id, parsed_vec, dim = _extract_schema_fields(
                CollectionSchema.from_dict(parsed_dict)
            )
            if parsed_vec:
                vec_field = parsed_vec
        meta = _CollectionMeta(
            primary_field=primary_field,
            auto_id=auto_id,
            vector_field=vec_field,
            dim=dim,
            distance_metric=metric,
        )
        self._collection_meta[collection_name] = meta
        return meta

    async def create_collection(
        self,
        collection_name: str,
        schema: Union[CollectionSchema, Dict[str, Any]],
        **kwargs: Any,
    ) -> None:
        parsed = schema if isinstance(schema, CollectionSchema) else CollectionSchema.from_dict(schema)
        primary_field, auto_id, vector_field, schema_dim = _extract_schema_fields(parsed)
        if not vector_field or not _is_valid_positive_int(schema_dim):
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=f"Collection schema for {collection_name!r} must define a FLOAT_VECTOR field with dim",
            )
        metric = str(kwargs.get("distance_metric", self._metric)).lower()
        if metric not in _METRIC_OPS:
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=f"Unsupported distance_metric: {metric!r}",
            )
        table_name, fq_table = self._fq_collection_table(collection_name)
        index_ddl = build_index_ddl(
            schema_name=self._schema,
            table_name=table_name,
            field_config=self._field_config,
            distance_metric=metric,
        )
        filter_idx_ddl = build_filter_index_ddl(schema_name=self._schema, table_name=table_name)
        async with self._engine.begin() as conn:
            await self._ensure_registry_table(conn)
            existing_row = await conn.execute(
                text(
                    f"SELECT schema_json, distance_metric FROM {self.fq_collections} "
                    "WHERE collection_name = :name"
                ),
                {"name": collection_name},
            )
            existing = existing_row.first()
            _validate_existing_collection(collection_name, existing, schema_dim, metric)
            await conn.execute(
                text(
                    f"""
                    CREATE TABLE IF NOT EXISTS {fq_table} (
                        doc_id TEXT PRIMARY KEY,
                        scope_id TEXT NOT NULL DEFAULT '',
                        user_id TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL DEFAULT '',
                        embedding {self._vector_type}({schema_dim}) NOT NULL,
                        metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
            )
            await conn.execute(text(index_ddl))
            await conn.execute(text(filter_idx_ddl))
            await conn.execute(
                text(
                    f"""
                    INSERT INTO {self.fq_collections}
                      (collection_name, table_name, distance_metric, schema_json, updated_at)
                    VALUES
                      (:name, :tbl, :metric, cast(:schema as jsonb), now())
                    ON CONFLICT (collection_name) DO UPDATE
                      SET schema_json = excluded.schema_json,
                          updated_at = now()
                    """
                ),
                {
                    "name": collection_name,
                    "tbl": table_name,
                    "metric": metric,
                    "schema": json.dumps(parsed.to_dict(), ensure_ascii=False),
                },
            )
        self._collection_meta[collection_name] = _CollectionMeta(
            primary_field=primary_field,
            auto_id=auto_id,
            vector_field=vector_field,
            dim=schema_dim,
            distance_metric=metric,
        )

    async def delete_collection(self, collection_name: str, **kwargs: Any) -> None:
        _, fq_table = self._fq_collection_table(collection_name)
        self._collection_meta.pop(collection_name, None)
        async with self._engine.begin() as conn:
            await conn.execute(text(f"DROP TABLE IF EXISTS {fq_table}"))
            await self._ensure_registry_table(conn)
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
            if _is_missing_relation_or_column(exc):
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

    def _prepare_doc_row(self, doc: Dict[str, Any], col_meta: _CollectionMeta) -> Dict[str, Any]:
        raw_pk = doc.get(col_meta.primary_field)
        if raw_pk is None:
            if col_meta.auto_id:
                doc_id = str(uuid.uuid4())
            else:
                raise build_error(
                    StatusCode.STORE_VECTOR_DOC_INVALID,
                    error_msg=f"Document must have primary key field '{col_meta.primary_field}'",
                )
        else:
            doc_id = str(raw_pk)

        raw_vec = doc.get(col_meta.vector_field)
        if not isinstance(raw_vec, list) or not raw_vec:
            raise build_error(
                StatusCode.STORE_VECTOR_DOC_INVALID,
                error_msg=f"Document '{doc_id}' must contain non-empty vector field '{col_meta.vector_field}'",
            )
        vec = [float(x) for x in raw_vec]
        content = str(doc.get("text") or doc.get("content") or "")
        meta = dict(doc.get("metadata") or {}) if isinstance(doc.get("metadata"), dict) else {}
        excluded = {col_meta.primary_field, col_meta.vector_field, "text", "content", "metadata"}
        for k, v in doc.items():
            if k not in excluded:
                meta[k] = v
        scope_id = str(doc.get("scope_id") or meta.get("scope_id") or "")
        user_id = str(doc.get("user_id") or meta.get("user_id") or "")
        return {
            "doc_id": doc_id,
            "scope_id": scope_id,
            "user_id": user_id,
            "content": content,
            "vec": _format_vector_literal(vec),
            "meta": json.dumps(meta, ensure_ascii=False, default=str),
        }

    async def add_docs(
        self,
        collection_name: str,
        docs: List[Dict[str, Any]],
        **kwargs: Any,
    ) -> None:
        if not docs:
            return
        _, fq_table = self._fq_collection_table(collection_name)
        upsert_sql = text(
            f"""
            INSERT INTO {fq_table} (
              doc_id, scope_id, user_id, content, embedding, metadata, updated_at
            )
            VALUES (
              :doc_id, :scope_id, :user_id, :content,
              cast(:vec as {self._vector_type}), cast(:meta as jsonb), now()
            )
            ON CONFLICT (doc_id) DO UPDATE SET
              scope_id = excluded.scope_id,
              user_id = excluded.user_id,
              content = excluded.content,
              embedding = excluded.embedding,
              metadata = excluded.metadata,
              updated_at = now()
            """
        )
        async with self._engine.begin() as conn:
            col_meta = await self._resolve_collection_meta(collection_name, conn)
            rows_payload = [self._prepare_doc_row(doc, col_meta) for doc in docs]
            await conn.execute(upsert_sql, rows_payload)

    @staticmethod
    def _build_filter_clause(filters: Optional[Dict[str, Any]]) -> tuple[str, Dict[str, Any]]:
        if not filters:
            return "TRUE", {}
        clauses: List[str] = []
        params: Dict[str, Any] = {}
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
        return (" AND ".join(clauses) if clauses else "TRUE"), params

    async def search(
        self,
        collection_name: str,
        query_vector: List[float],
        vector_field: str,
        top_k: int = 5,
        filters: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> List[VectorSearchResult]:
        if not _is_valid_positive_int(top_k):
            raise build_error(
                StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                error_msg=f"top_k must be a positive integer, got {top_k!r}",
            )
        _, fq_table = self._fq_collection_table(collection_name)
        where_sql, params = self._build_filter_clause(filters)
        params["qvec"] = _format_vector_literal(query_vector)
        params["top_k"] = top_k

        async with self._engine.connect() as conn:
            col_meta = await self._resolve_collection_meta(collection_name, conn)
            if vector_field and vector_field != col_meta.vector_field:
                raise build_error(
                    StatusCode.STORE_VECTOR_SCHEMA_INVALID,
                    error_msg=(
                        f"Vector field {vector_field!r} does not match schema field "
                        f"{col_meta.vector_field!r} for collection {collection_name!r}"
                    ),
                )
            metric = col_meta.distance_metric
            op, _ = _METRIC_OPS[metric]
            sql = (
                f"SELECT doc_id, scope_id, user_id, content, metadata, "
                f"(embedding {op} cast(:qvec as {self._vector_type})) AS raw_distance "
                f"FROM {fq_table} "
                f"WHERE {where_sql} "
                f"ORDER BY embedding {op} cast(:qvec as {self._vector_type}) ASC "
                f"LIMIT :top_k"
            )
            rows = (await conn.execute(text(sql), params)).fetchall()

        results: List[VectorSearchResult] = []
        for doc_id, scope_id, user_id, content, meta, raw_dist in rows:
            meta_dict = meta if isinstance(meta, dict) else (json.loads(meta) if meta else {})
            score = _normalize_distance_score(metric, float(raw_dist)) if raw_dist is not None else 0.0
            fields: Dict[str, Any] = {
                **meta_dict,
                "id": doc_id,
                col_meta.primary_field: doc_id,
                "text": content,
                "content": content,
                "scope_id": scope_id,
                "user_id": user_id,
                "metadata": meta_dict,
            }
            results.append(VectorSearchResult(score=score, fields=fields))
        return results

    async def delete_docs_by_ids(
        self, collection_name: str, ids: List[str], **kwargs: Any
    ) -> None:
        if not ids:
            return
        _, fq_table = self._fq_collection_table(collection_name)
        async with self._engine.begin() as conn:
            await conn.execute(
                text(f"DELETE FROM {fq_table} WHERE doc_id = ANY(:ids)"),
                {"ids": [str(x) for x in ids]},
            )

    async def delete_docs_by_filters(
        self, collection_name: str, filters: Dict[str, Any], **kwargs: Any
    ) -> None:
        if not filters:
            return
        _, fq_table = self._fq_collection_table(collection_name)
        where_sql, params = self._build_filter_clause(filters)
        async with self._engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM {fq_table} WHERE {where_sql}"), params)

    async def list_collection_names(self) -> List[str]:
        try:
            async with self._engine.connect() as conn:
                rows = (await conn.execute(text(f"SELECT collection_name FROM {self.fq_collections}"))).fetchall()
                return [str(r[0]) for r in rows]
        except Exception as exc:  # noqa: BLE001 — fresh DB before first create_collection
            if _is_missing_relation_or_column(exc):
                return []
            raise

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
            row = await conn.execute(
                text(
                    f"""
                    UPDATE {self.fq_collections}
                       SET metadata_json = COALESCE(metadata_json, '{{}}'::jsonb)
                                           || cast(:meta as jsonb),
                           updated_at = now()
                     WHERE collection_name = :name
                    RETURNING collection_name
                    """
                ),
                {
                    "name": collection_name,
                    "meta": json.dumps(metadata, ensure_ascii=False),
                },
            )
            if row.first() is None:
                raise ValueError(f"Collection not found: {collection_name}")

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
