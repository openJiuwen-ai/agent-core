# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""
Backward-compatible memory index for legacy KV + Vector store data.

.. deprecated::
    This module provides ``SimpleMemoryIndex`` for operating on data created by
    the old SemanticStore + UserMemStore architecture.  It may be removed in a
    future release once migration is complete.

Legacy data layout
------------------
- KV store key:    ``UMD/{user_id}/{scope_id}/{mem_id}``
- KV store value:  JSON dict with ``id``, ``mem``, ``mem_type``, ``timestamp``, …
- Vector collection: ``uid_{user_id}_gid_{scope_id}_mtype_{mem_type}``
- Vector schema:   ``id`` (VARCHAR) + ``embedding`` (FLOAT_VECTOR)
"""

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import memory_logger
from openjiuwen.core.common.logging.events import LogEventType
from openjiuwen.core.foundation.store.base_kv_store import BaseKVStore
from openjiuwen.core.foundation.store.base_memory_index import BaseMemoryIndex, MemoryDoc, StorageCodec
from openjiuwen.core.foundation.store.base_vector_store import (
    BaseVectorStore,
    CollectionSchema,
    FieldSchema,
    VectorDataType,
)


class SimpleMemoryIndex(BaseMemoryIndex):
    """
    Backward-compatible memory index for legacy KV + Vector store data.

    WARNING: This class exists solely for backward compatibility with data written
    by the old SemanticStore + UserMemStore architecture.  It may be removed in a
    future version.  Do not build new features or long-lived components on top of
    this class.
    """

    _KV_PREFIX = "UMD"
    _KV_SEP = "/"
    _IDS_SUFFIX = "ids"

    _BYTE_NUM_PER_ID = 24
    _ID_DELIMITER = "\x1f"

    def __init__(
        self,
        kv_store: BaseKVStore,
        vector_store: BaseVectorStore,
        embedding_model: Any = None,
    ):
        self._kv_store = kv_store
        self._vector_store = vector_store
        self._embedding_model = embedding_model
        self._created_collections: set[str] = set()
        self._schema_version = 0
        self._backups: dict[str, dict[str, Any]] = {}
        self._codec: StorageCodec | None = None

    def set_embedding_model(self, embedding_model: Any) -> None:
        self._embedding_model = embedding_model

    def set_storage_codec(self, codec: StorageCodec) -> None:
        self._codec = codec

    def _read_kv_value(self, raw: bytes | str | None) -> str | None:
        if raw is None:
            return None
        if isinstance(raw, bytes):
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                memory_logger.warning(
                    "Skipping corrupt memory record: non-UTF-8 payload",
                    event_type=LogEventType.MEMORY_STORE,
                    metadata={"raw_size": len(raw)},
                )
                return None
        return raw

    def _write_kv_value(self, text: str) -> bytes:
        return text.encode("utf-8")

    async def _read_tracking_value(self, key: str, corrupt_status: StatusCode) -> str | None:
        """Read a tracking-index value without degrading a corrupt payload to empty.

        Tracking values drive destructive rewrites (appending overwrites the whole
        list, removal may delete the key), so a non-UTF-8 payload must raise a
        clear error instead of becoming "" — the original bytes stay in the KV
        store for repair.
        """
        raw = await self._kv_store.get(key)
        if raw is None:
            return None
        if isinstance(raw, bytes):
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                memory_logger.error(
                    "Corrupt tracking index payload (non-UTF-8); refusing to rewrite",
                    event_type=LogEventType.MEMORY_STORE,
                    metadata={"key": key, "raw_size": len(raw)},
                )
                raise build_error(
                    corrupt_status,
                    memory_type="tracking index",
                    error_msg="tracking index payload is corrupt (non-UTF-8); "
                    "original bytes preserved, repair the index before writing",
                    cause=exc,
                ) from exc
        return raw

    # ------------------------------------------------------------------ #
    #  KV helpers                                                         #
    # ------------------------------------------------------------------ #

    def _kv_mem_key(self, user_id: str, scope_id: str, mem_id: str) -> str:
        return f"{self._KV_PREFIX}{self._KV_SEP}{user_id}{self._KV_SEP}{scope_id}{self._KV_SEP}{mem_id}"

    def _kv_ids_key(self, user_id: str, scope_id: str, mem_type: str | None = None) -> str:
        if mem_type is None:
            return (f"{self._KV_PREFIX}{self._KV_SEP}{user_id}{self._KV_SEP}"
                    f"{scope_id}{self._KV_SEP}{self._IDS_SUFFIX}")
        return (f"{self._KV_PREFIX}{self._KV_SEP}{user_id}{self._KV_SEP}"
                f"{scope_id}{self._KV_SEP}{mem_type}{self._KV_SEP}{self._IDS_SUFFIX}")

    @staticmethod
    def _parse_all_ids(raw: str) -> list[str]:
        if not raw:
            return []
        if SimpleMemoryIndex._ID_DELIMITER in raw:
            return [part for part in raw.split(SimpleMemoryIndex._ID_DELIMITER) if part]
        bpid = SimpleMemoryIndex._BYTE_NUM_PER_ID
        n = len(raw) // bpid
        return [raw[i * bpid:(i + 1) * bpid] for i in range(n)]

    @staticmethod
    def _append_id(raw: str, mem_id: str) -> str:
        sep = SimpleMemoryIndex._ID_DELIMITER
        bpid = SimpleMemoryIndex._BYTE_NUM_PER_ID
        if not raw:
            # Keep single legacy 24-char IDs byte-identical; prefix non-24-char IDs
            # so _parse_all_ids never slices them into fixed 24-char chunks.
            return mem_id if len(mem_id) == bpid else sep + mem_id
        if sep in raw:
            return raw + sep + mem_id
        if len(raw) % bpid == 0 and len(mem_id) == bpid:
            return raw + mem_id
        existing = SimpleMemoryIndex._parse_all_ids(raw)
        if not existing:
            return mem_id if len(mem_id) == bpid else sep + mem_id
        return sep.join([*existing, mem_id])

    @staticmethod
    def _remove_id(raw: str, mem_id: str) -> str:
        sep = SimpleMemoryIndex._ID_DELIMITER
        bpid = SimpleMemoryIndex._BYTE_NUM_PER_ID
        if sep in raw:
            parts = [part for part in raw.split(sep) if part and part != mem_id]
            if not parts:
                return ""
            if len(parts) == 1 and len(parts[0]) != bpid:
                return sep + parts[0]
            return sep.join(parts)
        total = len(raw) // bpid
        for i in range(total):
            s, e = i * bpid, (i + 1) * bpid
            if raw[s:e] == mem_id:
                return raw[:s] + raw[e:]
        return raw

    async def _add_id_to_tracking(
        self, user_id: str, scope_id: str, mem_id: str, mem_type: str,
    ) -> None:
        # Global IDs
        key = self._kv_ids_key(user_id, scope_id)
        val = await self._read_tracking_value(key, StatusCode.MEMORY_ADD_MEMORY_EXECUTION_ERROR) or ""
        if mem_id not in self._parse_all_ids(val):
            await self._kv_store.set(key, self._write_kv_value(self._append_id(val, mem_id)))
        # Type-specific IDs
        tkey = self._kv_ids_key(user_id, scope_id, mem_type)
        tval = await self._read_tracking_value(tkey, StatusCode.MEMORY_ADD_MEMORY_EXECUTION_ERROR) or ""
        if mem_id not in self._parse_all_ids(tval):
            await self._kv_store.set(tkey, self._write_kv_value(self._append_id(tval, mem_id)))

    async def _remove_id_from_tracking(
        self, user_id: str, scope_id: str, mem_id: str, mem_type: str | None,
    ) -> None:
        await self._remove_id_from_global_tracking(user_id, scope_id, mem_id)
        if mem_type:
            await self._remove_id_from_type_tracking(user_id, scope_id, mem_id, mem_type)
            return
        # The record's type is unrecoverable (corrupt payload or a missing
        # mem_type field): clean the id from every per-type index of the scope
        # so no dangling entry is left behind.
        prefix = (f"{self._KV_PREFIX}{self._KV_SEP}{user_id}{self._KV_SEP}"
                  f"{scope_id}{self._KV_SEP}")
        all_kv = await self._kv_store.get_by_prefix(prefix)
        for key in all_kv:
            parts = key.split(self._KV_SEP)
            if len(parts) == 5 and parts[4] == self._IDS_SUFFIX:
                await self._remove_id_from_type_tracking(user_id, scope_id, mem_id, parts[3])

    async def _remove_id_from_global_tracking(self, user_id: str, scope_id: str, mem_id: str) -> None:
        key = self._kv_ids_key(user_id, scope_id)
        val = await self._read_tracking_value(key, StatusCode.MEMORY_DELETE_MEMORY_EXECUTION_ERROR) or ""
        new_val = self._remove_id(val, mem_id)
        if new_val == val:
            return
        if new_val:
            await self._kv_store.set(key, self._write_kv_value(new_val))
        else:
            await self._kv_store.delete(key)

    async def _remove_id_from_type_tracking(
        self, user_id: str, scope_id: str, mem_id: str, mem_type: str,
    ) -> None:
        tkey = self._kv_ids_key(user_id, scope_id, mem_type)
        tval = await self._read_tracking_value(tkey, StatusCode.MEMORY_DELETE_MEMORY_EXECUTION_ERROR) or ""
        new_tval = self._remove_id(tval, mem_id)
        if new_tval == tval:
            return
        if new_tval:
            await self._kv_store.set(tkey, self._write_kv_value(new_tval))
        else:
            await self._kv_store.delete(tkey)

    async def _preflight_tracking(
        self,
        user_id: str,
        scope_id: str,
        mem_types: set[str],
        status: StatusCode,
    ) -> None:
        """Reject corrupt tracking values before any record or vector mutation."""
        await self._read_tracking_value(self._kv_ids_key(user_id, scope_id), status)
        for mem_type in mem_types:
            await self._read_tracking_value(self._kv_ids_key(user_id, scope_id, mem_type), status)

    async def _preflight_delete(self, user_id: str, scope_id: str, ids: list[str]) -> None:
        """Resolve every index touched by a batch before deleting its first item."""
        mem_types: set[str] = set()
        scan_types = False
        for mid in ids:
            stored = await self._kv_store.get(self._kv_mem_key(user_id, scope_id, mid))
            if stored is None:
                continue
            raw = self._read_kv_value(stored)
            try:
                data = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                data = None
            mem_type = data.get("mem_type") if isinstance(data, dict) else None
            if mem_type:
                mem_types.add(mem_type)
            else:
                scan_types = True
        if scan_types:
            prefix = f"{self._KV_PREFIX}{self._KV_SEP}{user_id}{self._KV_SEP}{scope_id}{self._KV_SEP}"
            for key in await self._kv_store.get_by_prefix(prefix):
                parts = key.split(self._KV_SEP)
                if len(parts) == 5 and parts[4] == self._IDS_SUFFIX:
                    mem_types.add(parts[3])
        await self._preflight_tracking(user_id, scope_id, mem_types, StatusCode.MEMORY_DELETE_MEMORY_EXECUTION_ERROR)

    # ------------------------------------------------------------------ #
    #  Data conversion                                                    #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _kv_data_to_memory_doc(data: dict[str, Any], mem_id: str) -> MemoryDoc:
        skip = {"id", "mem", "mem_type", "timestamp", "user_id", "scope_id"}
        extra = {k: v for k, v in data.items() if k not in skip}

        ts_raw = data.get("timestamp", "")
        if isinstance(ts_raw, datetime):
            timestamp = ts_raw
        elif isinstance(ts_raw, str) and ts_raw:
            timestamp = None
            for fmt in ("%Y-%m-%d %H-%M-%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    timestamp = datetime.strptime(ts_raw, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
            if timestamp is None:
                try:
                    timestamp = datetime.fromisoformat(ts_raw)
                except ValueError:
                    timestamp = datetime.now(timezone.utc).astimezone()
        elif isinstance(ts_raw, (int, float)):
            # Unit-normalize before giving up: a value stored in milliseconds
            # (abs >= 1e11) is losslessly recoverable by scaling to seconds.
            # bool is an int subclass, so True/False also land here and resolve
            # to the same stable epoch-adjacent sentinel they produced before.
            seconds = ts_raw / 1000 if abs(ts_raw) >= 1e11 else ts_raw
            try:
                timestamp = datetime.fromtimestamp(seconds, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                # Corrupted or out-of-range numeric timestamps must not poison
                # the whole read-back path for this user/scope. Fall back to a
                # stable sentinel (epoch) instead of now(): list_memories sorts
                # by timestamp, so a per-read now() would float the dirty record
                # above every real memory AND return a different value on each
                # read, breaking downstream dedup / incremental-sync logic.
                # Keep the raw value in extra for forensics.
                timestamp = datetime.fromtimestamp(0, tz=timezone.utc)
                extra["timestamp_raw"] = ts_raw
                memory_logger.warning(
                    "Unreadable numeric timestamp in memory record; "
                    "falling back to epoch sentinel.",
                    event_type=LogEventType.MEMORY_RETRIEVE,
                    metadata={"mem_id": mem_id, "timestamp_raw": str(ts_raw)},
                )
        else:
            # Missing/None/empty timestamps keep the pre-existing now() default.
            timestamp = datetime.now(timezone.utc).astimezone()

        return MemoryDoc(
            id=mem_id,
            text=data.get("mem", ""),
            type=data.get("mem_type", ""),
            timestamp=timestamp,
            fields=extra,
        )

    @staticmethod
    def _memory_doc_to_kv_data(doc: MemoryDoc, user_id: str, scope_id: str) -> dict[str, Any]:
        ts = doc.timestamp.strftime("%Y-%m-%d %H-%M-%S") if doc.timestamp else datetime.now(
            timezone.utc).astimezone().strftime("%Y-%m-%d %H-%M-%S")
        return {
            "id": doc.id,
            "user_id": user_id,
            "scope_id": scope_id,
            "mem": doc.text,
            "mem_type": doc.type,
            "timestamp": ts,
            **doc.fields,
        }

    def _decode_record_doc(self, mem_id: str, decoded: str) -> MemoryDoc | None:
        """Decode one record payload into a MemoryDoc; None marks a corrupt record.

        The per-record conversion boundary (codec decode + timestamp parsing +
        MemoryDoc validation) judges field-level corruption so batch reads still
        return the healthy records. Real I/O errors happen in the KV store before
        this boundary and keep their error semantics.
        """
        try:
            data = json.loads(decoded)
        except json.JSONDecodeError:
            memory_logger.warning(
                "Skipping corrupt memory record: invalid JSON payload",
                event_type=LogEventType.MEMORY_STORE,
                metadata={"mem_id": mem_id},
            )
            return None
        if not isinstance(data, dict):
            memory_logger.warning(
                "Skipping corrupt memory record: non-object JSON payload",
                event_type=LogEventType.MEMORY_STORE,
                metadata={"mem_id": mem_id},
            )
            return None
        try:
            if self._codec is not None and "mem" in data:
                data["mem"] = self._codec.decode(data["mem"])
            return self._kv_data_to_memory_doc(data, mem_id)
        except (ValidationError, TypeError, ValueError, AttributeError, OverflowError, OSError) as exc:
            memory_logger.warning(
                "Skipping corrupt memory record: malformed record fields",
                event_type=LogEventType.MEMORY_STORE,
                metadata={"mem_id": mem_id, "error": str(exc)},
            )
            return None

    # ------------------------------------------------------------------ #
    #  Vector helpers                                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _get_collection_name(user_id: str, scope_id: str, mem_type: str) -> str:
        return f"uid_{user_id}_gid_{scope_id}_mtype_{mem_type}"

    @staticmethod
    def _parse_mem_type_from_collection(name: str) -> str | None:
        if "_mtype_" in name:
            return name.rsplit("_mtype_", 1)[-1]
        return None

    async def _ensure_collection(self, name: str, dim: int) -> None:
        if name in self._created_collections:
            return
        if await self._vector_store.collection_exists(name):
            self._created_collections.add(name)
            return
        schema = CollectionSchema(description="Semantic memory collection", enable_dynamic_field=False)
        schema.add_field(FieldSchema(name="id", dtype=VectorDataType.VARCHAR, max_length=256, is_primary=True))
        schema.add_field(FieldSchema(name="embedding", dtype=VectorDataType.FLOAT_VECTOR, dim=dim))
        await self._vector_store.create_collection(name, schema)
        self._created_collections.add(name)

    async def _collections_for(self, user_id: str, scope_id: str) -> list[str]:
        prefix = f"uid_{user_id}_gid_{scope_id}_mtype_"
        names = await self._vector_store.list_collection_names()
        return [n for n in names if n.startswith(prefix)]

    # ------------------------------------------------------------------ #
    #  BaseMemoryIndex implementation                                     #
    # ------------------------------------------------------------------ #

    async def add_memories(self, user_id: str, scope_id: str, memories: list[MemoryDoc]) -> None:
        """Add or update memory documents (writes to both KV and vector stores)."""
        if not memories:
            return

        self._validate_ids([m.id for m in memories])

        old_types_by_id: dict[str, str] = {}
        for m in memories:
            if m.id in old_types_by_id:
                continue
            stored = await self._kv_store.get(self._kv_mem_key(user_id, scope_id, m.id))
            if stored is None:
                continue
            raw = self._read_kv_value(stored)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            old_type = data.get("mem_type") if isinstance(data, dict) else None
            if old_type and old_type != m.type:
                old_types_by_id[m.id] = old_type

        await self._preflight_tracking(
            user_id, scope_id, {memory.type for memory in memories} | set(old_types_by_id.values()),
            StatusCode.MEMORY_ADD_MEMORY_EXECUTION_ERROR,
        )
        by_type: dict[str, list[MemoryDoc]] = {}
        for m in memories:
            by_type.setdefault(m.type, []).append(m)

        for mem_type, docs in by_type.items():
            col = self._get_collection_name(user_id, scope_id, mem_type)
            texts = [d.text for d in docs]

            if self._embedding_model:
                embeddings = await self._embedding_model.embed_documents(texts)
            else:
                memory_logger.error(
                    "Embedding model not initialized.",
                    event_type=LogEventType.MEMORY_STORE,
                    scope_id=scope_id,
                    metadata={"collection": col},
                )
                raise build_error(
                    StatusCode.MEMORY_ADD_MEMORY_EXECUTION_ERROR,
                    memory_type="vector store",
                    error_msg="vector store failed: embedding model not initialized",
                )

            if embeddings:
                await self._ensure_collection(col, len(embeddings[0]))

            await self._vector_store.add_docs(
                col, [{"id": d.id, "embedding": e} for d, e in zip(docs, embeddings)]
            )

            for doc in docs:
                kv_key = self._kv_mem_key(user_id, scope_id, doc.id)
                kv_data = self._memory_doc_to_kv_data(doc, user_id, scope_id)
                if self._codec is not None:
                    kv_data["mem"] = self._codec.encode(kv_data.get("mem", ""))
                await self._kv_store.set(
                    kv_key,
                    self._write_kv_value(json.dumps(kv_data)),
                )
                await self._add_id_to_tracking(user_id, scope_id, doc.id, mem_type)

        for mem_id, old_type in old_types_by_id.items():
            await self._remove_id_from_type_tracking(user_id, scope_id, mem_id, old_type)
            old_col = self._get_collection_name(user_id, scope_id, old_type)
            if await self._vector_store.collection_exists(old_col):
                await self._vector_store.delete_docs_by_ids(old_col, [mem_id])

    async def search(
        self,
        user_id: str,
        scope_id: str,
        query: str,
        mem_types: list[str] | None = None,
        top_k: int = 10,
    ) -> list[tuple[MemoryDoc, float]]:
        """Search memories via vector similarity, then fetch content from KV store."""
        if not self._embedding_model:
            memory_logger.error(
                "Embedding model not initialized.",
                event_type=LogEventType.MEMORY_RETRIEVE,
                scope_id=scope_id,
            )
            return []

        query_vec = await self._embedding_model.embed_query(query)

        if mem_types:
            types = mem_types
        else:
            cols = await self._collections_for(user_id, scope_id)
            types = [t for t in (self._parse_mem_type_from_collection(c) for c in cols) if t]

        results: list[tuple[MemoryDoc, float]] = []
        for mt in types:
            col = self._get_collection_name(user_id, scope_id, mt)
            if not await self._vector_store.collection_exists(col):
                continue

            hits = await self._vector_store.search(
                collection_name=col,
                query_vector=query_vec,
                vector_field="embedding",
                top_k=top_k,
            )

            hit_ids: list[str] = []
            scores: dict[str, float] = {}
            for h in hits:
                mid = h.fields.get("id", "")
                if mid:
                    hit_ids.append(mid)
                    scores[mid] = h.score

            if not hit_ids:
                continue

            keys = [self._kv_mem_key(user_id, scope_id, mid) for mid in hit_ids]
            values = await self._kv_store.mget(keys)

            for mid, raw in zip(hit_ids, values):
                decoded = self._read_kv_value(raw)
                if decoded is None:
                    continue
                doc = self._decode_record_doc(mid, decoded)
                if doc is not None:
                    results.append((doc, scores.get(mid, 0.0)))

        results.sort(key=lambda x: x[1], reverse=True)
        return results[:top_k]

    @classmethod
    def _validate_ids(cls, ids: list[str]) -> None:
        """Reject memory IDs containing the tracking-key delimiter before mutation."""
        for mem_id in ids:
            if cls._ID_DELIMITER in mem_id:
                raise build_error(
                    StatusCode.MEMORY_ADD_MEMORY_EXECUTION_ERROR,
                    memory_type="tracking index",
                    error_msg=f"memory id must not contain delimiter character {cls._ID_DELIMITER!r}",
                )

    async def update_memories(self, user_id: str, scope_id: str, memories: list[MemoryDoc]) -> None:
        """Update memories by deleting old ones then adding new ones."""
        if not memories:
            return
        ids = [m.id for m in memories]
        self._validate_ids(ids)
        await self._preflight_tracking(
            user_id, scope_id, {memory.type for memory in memories}, StatusCode.MEMORY_ADD_MEMORY_EXECUTION_ERROR,
        )
        await self._preflight_delete(user_id, scope_id, ids)
        await self.delete_memories(user_id, scope_id, ids)
        await self.add_memories(user_id, scope_id, memories)

    async def delete_memories(self, user_id: str, scope_id: str, ids: list[str]) -> None:
        """Delete memory documents from both KV and vector stores."""
        if not ids:
            return

        await self._preflight_delete(user_id, scope_id, ids)
        for mid in ids:
            kv_key = self._kv_mem_key(user_id, scope_id, mid)
            stored = await self._kv_store.get(kv_key)
            if stored is None:
                await self._remove_id_from_global_tracking(user_id, scope_id, mid)
                continue
            raw = self._read_kv_value(stored)

            mem_type = None
            if raw:
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    memory_logger.warning(
                        "Deleting corrupt memory record without type info: invalid JSON payload",
                        event_type=LogEventType.MEMORY_STORE,
                        scope_id=scope_id,
                        metadata={"mem_id": mid},
                    )
                else:
                    if isinstance(data, dict):
                        mem_type = data.get("mem_type")
                    else:
                        memory_logger.warning(
                            "Deleting corrupt memory record without type info: non-object JSON payload",
                            event_type=LogEventType.MEMORY_STORE,
                            scope_id=scope_id,
                            metadata={"mem_id": mid},
                        )

            await self._kv_store.delete(kv_key)
            await self._remove_id_from_tracking(user_id, scope_id, mid, mem_type)

        cols = await self._collections_for(user_id, scope_id)
        for col in cols:
            await self._vector_store.delete_docs_by_ids(col, ids)

    async def delete_by_user(self, user_id: str) -> None:
        """Delete all memories for a user across all scopes."""
        kv_prefix = f"{self._KV_PREFIX}{self._KV_SEP}{user_id}{self._KV_SEP}"
        await self._kv_store.delete_by_prefix(kv_prefix)

        all_cols = await self._vector_store.list_collection_names()
        marker = f"uid_{user_id}_gid_"
        for col in all_cols:
            if col.startswith(marker):
                await self._vector_store.delete_collection(col)
                self._created_collections.discard(col)

    async def delete_by_scope(self, scope_id: str) -> None:
        """Delete all memories for a scope across all users."""
        kv_prefix = f"{self._KV_PREFIX}{self._KV_SEP}"
        all_kv = await self._kv_store.get_by_prefix(kv_prefix)
        to_delete = []
        for key in all_kv:
            parts = key.split(self._KV_SEP)
            if len(parts) >= 3 and parts[2] == scope_id:
                to_delete.append(key)
        if to_delete:
            await self._kv_store.batch_delete(to_delete)

        scope_marker = f"_gid_{scope_id}_mtype_"
        for col in await self._vector_store.list_collection_names():
            if col.startswith("uid_") and scope_marker in col:
                await self._vector_store.delete_collection(col)
                self._created_collections.discard(col)

    async def delete_by_user_and_scope(self, user_id: str, scope_id: str) -> None:
        """Delete all memories for a specific user and scope."""
        kv_prefix = f"{self._KV_PREFIX}{self._KV_SEP}{user_id}{self._KV_SEP}{scope_id}{self._KV_SEP}"
        await self._kv_store.delete_by_prefix(kv_prefix)

        for col in await self._collections_for(user_id, scope_id):
            await self._vector_store.delete_collection(col)
            self._created_collections.discard(col)

    async def get_by_id(self, user_id: str, scope_id: str, mem_id: str) -> MemoryDoc | None:
        """Retrieve a single memory document by ID from the KV store."""
        raw = self._read_kv_value(await self._kv_store.get(self._kv_mem_key(user_id, scope_id, mem_id)))
        if raw is None:
            return None
        return self._decode_record_doc(mem_id, raw)

    async def list_memories(self, user_id: str, scope_id: str, offset: int = 0,
                            limit: int = 100, mem_types: list[str] | None = None) -> list[MemoryDoc]:
        """List memory documents with pagination, reading from the KV store."""
        ids_key = self._kv_ids_key(user_id, scope_id)
        raw = self._read_kv_value(await self._kv_store.get(ids_key)) or ""
        if not raw:
            return []

        all_ids = self._parse_all_ids(raw)
        if not all_ids:
            return []

        keys = [self._kv_mem_key(user_id, scope_id, mid) for mid in all_ids]
        values = await self._kv_store.mget(keys)

        docs: list[MemoryDoc] = []
        for mid, val in zip(all_ids, values):
            decoded = self._read_kv_value(val)
            if decoded is None:
                continue
            doc = self._decode_record_doc(mid, decoded)
            if doc is not None and (not mem_types or doc.type in mem_types):
                docs.append(doc)
        if mem_types:
            type_order = {mt: i for i, mt in enumerate(mem_types)}
            docs.sort(key=lambda d: (type_order.get(d.type, len(type_order)), -d.timestamp.timestamp()))
        return docs[offset:offset + limit]

    def get_schema_version(self) -> int:
        return self._schema_version

    def update_schema_version(self, version: int) -> None:
        self._schema_version = version

    async def create_backup(self) -> str:
        bid = str(uuid.uuid4())
        self._backups[bid] = {"schema_version": self._schema_version}
        return bid

    async def restore_backup(self, backup_id: str) -> None:
        if backup_id not in self._backups:
            raise ValueError(f"Backup {backup_id} not found")
        self._schema_version = self._backups[backup_id]["schema_version"]

    async def cleanup_backup(self, backup_id: str) -> None:
        self._backups.pop(backup_id, None)

    async def list_user_scopes(self) -> list[tuple[str, str]]:
        """List all (user_id, scope_id) pairs by scanning KV keys."""
        kv_prefix = f"{self._KV_PREFIX}{self._KV_SEP}"
        all_kv = await self._kv_store.get_by_prefix(kv_prefix)
        scopes: set[tuple[str, str]] = set()
        for key in all_kv:
            parts = key.split(self._KV_SEP)
            if len(parts) >= 3:
                scopes.add((parts[1], parts[2]))
        return list(scopes)
