# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for SimpleMemoryIndex: old-framework compatibility and operations.

The phases tested are:
  1. Write data using the old framework (UserMemStore + SemanticStore).
  2. Operate on that data through SimpleMemoryIndex.
"""

import asyncio
import json
import math
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.common.security.crypt_utils import (
    AesGcmCrypt,
    CryptUtils,
)
from openjiuwen.core.common.utils.singleton import Singleton
from openjiuwen.core.foundation.store.base_memory_index import MemoryDoc
from openjiuwen.core.foundation.store.base_vector_store import (
    BaseVectorStore,
    VectorSearchResult,
)
from openjiuwen.core.foundation.store.index.simple_memory_index import SimpleMemoryIndex
from openjiuwen.core.foundation.store.kv.in_memory_kv_store import InMemoryKVStore
from openjiuwen.core.memory.codec.aes_storage_codec import AesStorageCodec
from openjiuwen.core.memory.common.base import generate_idx_name
from openjiuwen.core.memory.manage.mem_model.semantic_store import SemanticStore
from openjiuwen.core.memory.manage.mem_model.user_mem_store import UserMemStore


# ---------------------------------------------------------------------------
#  Test helpers
# ---------------------------------------------------------------------------

_UID = "test_user"
_SID = "test_scope"
_DIM = 8


def _make_id(n: int) -> str:
    """Generate a 24-char zero-padded ID (matches old DataIdManager format)."""
    return f"{n:024d}"


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


class FakeEmbedding:
    """Deterministic embedding used across all tests."""

    def __init__(self, dim: int = _DIM):
        self._dim = dim
        self.limiter = asyncio.Semaphore(10)

    async def embed_query(self, text: str, **_kw) -> list[float]:
        return self._embed(text)

    async def embed_documents(self, texts: list[str], **_kw) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    @property
    def dimension(self) -> int:
        return self._dim

    def _embed(self, text: str) -> list[float]:
        vec = [0.0] * self._dim
        for i, ch in enumerate(text):
            vec[i % self._dim] += ord(ch) * 0.01
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec] if norm else vec


class _MemVectorStore(BaseVectorStore):
    """Minimal in-memory vector store with cosine-similarity search."""

    def __init__(self):
        self._cols: dict[str, dict] = {}        # name -> metadata
        self._docs: dict[str, list[dict]] = {}   # name -> [doc, ...]

    async def create_collection(self, collection_name, schema, **_kw):
        self._cols[collection_name] = {}
        self._docs.setdefault(collection_name, [])

    async def delete_collection(self, collection_name, **_kw):
        self._cols.pop(collection_name, None)
        self._docs.pop(collection_name, None)

    async def collection_exists(self, collection_name, **_kw) -> bool:
        return collection_name in self._cols

    async def get_schema(self, collection_name, **_kw):
        return None

    async def add_docs(self, collection_name, docs, **_kw):
        bucket = self._docs.setdefault(collection_name, [])
        for doc in docs:
            idx = next(
                (i for i, d in enumerate(bucket) if d.get("id") == doc.get("id")),
                None,
            )
            if idx is not None:
                bucket[idx] = doc
            else:
                bucket.append(doc)

    async def search(
        self, collection_name, query_vector, vector_field, top_k=5,
        filters=None, output_fields=None, **_kw,
    ):
        bucket = self._docs.get(collection_name, [])
        results: list[VectorSearchResult] = []
        for doc in bucket:
            if filters and not all(doc.get(k) == v for k, v in filters.items()):
                continue
            score = _cosine(query_vector, doc.get(vector_field, []))
            fields = {k: v for k, v in doc.items() if k != vector_field}
            results.append(VectorSearchResult(score=score, fields=fields))
        results.sort(key=lambda r: r.score, reverse=True)
        return results[:top_k]

    async def delete_docs_by_ids(self, collection_name, ids, **_kw):
        if collection_name in self._docs:
            self._docs[collection_name] = [d for d in self._docs[collection_name] if d.get("id") not in ids]

    async def delete_docs_by_filters(self, collection_name, filters, **_kw):
        if collection_name in self._docs:
            self._docs[collection_name] = [
                d for d in self._docs[collection_name]
                if not all(d.get(k) == v for k, v in filters.items())
            ]

    async def list_collection_names(self) -> list[str]:
        return list(self._cols)

    async def get_collection_metadata(self, collection_name) -> dict:
        return self._cols.get(collection_name, {})

    async def update_collection_metadata(self, collection_name, metadata):
        if collection_name in self._cols:
            self._cols[collection_name].update(metadata)

    async def update_schema(self, collection_name, operations):
        pass


# ---------------------------------------------------------------------------
#  Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def kv():
    return InMemoryKVStore()


@pytest.fixture()
def vec():
    return _MemVectorStore()


@pytest.fixture()
def emb():
    return FakeEmbedding()


# ---------------------------------------------------------------------------
#  Old-framework write helper
# ---------------------------------------------------------------------------

_OLD_RECORDS = [
    (_make_id(1), "Alice likes Python"),
    (_make_id(2), "Bob prefers Go"),
    (_make_id(3), "Charlie works on AI"),
]
_MEM_TYPE = "user_profile"


@pytest.fixture(autouse=True)
def _clean_crypt():
    Singleton._instances.pop(AesGcmCrypt, None)
    CryptUtils._CRYPT_REGISTRY.clear()
    yield
    Singleton._instances.pop(AesGcmCrypt, None)
    CryptUtils._CRYPT_REGISTRY.clear()


@pytest.fixture
def crypto_key():
    return b"0123456789abcdef0123456789abcdef"


async def _write_via_old_framework(kv_store, vec_store, emb):
    """Write test data using the old SemanticStore + UserMemStore path."""
    user_mem = UserMemStore(kv_store)
    sem_store = SemanticStore(vec_store, emb)
    table = generate_idx_name(_UID, _SID, _MEM_TYPE)
    ts = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")

    for mem_id, text in _OLD_RECORDS:
        data = {
            "id": mem_id,
            "user_id": _UID,
            "scope_id": _SID,
            "mem": text,
            "source_id": "",
            "mem_type": _MEM_TYPE,
            "timestamp": ts,
        }
        await user_mem.write(_UID, _SID, mem_id, data)
        await sem_store.add_docs([(mem_id, text)], table, scope_id=_SID)


# ===========================================================================
#  Phase 1+2: old framework writes  →  SimpleMemoryIndex reads
# ===========================================================================


class TestSimpleMemoryIndexReadsOldData:
    """Verify SimpleMemoryIndex can read data written by the old framework."""

    @staticmethod
    @pytest.mark.asyncio
    async def test_get_by_id(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        doc = await idx.get_by_id(_UID, _SID, _make_id(1))
        assert doc is not None
        assert doc.text == "Alice likes Python"
        assert doc.type == _MEM_TYPE
        assert doc.timestamp != ""

    @staticmethod
    @pytest.mark.asyncio
    async def test_get_by_id_not_found(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        assert await idx.get_by_id(_UID, _SID, _make_id(99)) is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_search_finds_relevant(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        results = await idx.search(_UID, _SID, "Alice likes Python", top_k=3)
        assert len(results) >= 1
        top_doc, top_score = results[0]
        assert "Alice" in top_doc.text
        assert top_score > 0

    @staticmethod
    @pytest.mark.asyncio
    async def test_search_with_mem_type_filter(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        results = await idx.search(_UID, _SID, "programming", mem_types=[_MEM_TYPE], top_k=5)
        assert len(results) >= 1
        for doc, _ in results:
            assert doc.type == _MEM_TYPE

    @staticmethod
    @pytest.mark.asyncio
    async def test_search_no_type_discovers_collections(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        # mem_type=None → auto-discover from existing collections
        results = await idx.search(_UID, _SID, "AI", top_k=5)
        assert len(results) >= 1
        texts = {doc.text for doc, _ in results}
        assert texts == {"Alice likes Python", "Bob prefers Go", "Charlie works on AI"}

    @staticmethod
    @pytest.mark.asyncio
    async def test_list_memories_returns_all(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        docs = await idx.list_memories(_UID, _SID, 0, 100)
        assert len(docs) == 3
        texts = {d.text for d in docs}
        assert "Alice likes Python" in texts
        assert "Bob prefers Go" in texts
        assert "Charlie works on AI" in texts

    @staticmethod
    @pytest.mark.asyncio
    async def test_list_memories_pagination(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        page1 = await idx.list_memories(_UID, _SID, 0, 2)
        page2 = await idx.list_memories(_UID, _SID, 2, 2)
        assert len(page1) == 2
        assert len(page2) == 1
        # No overlap
        ids_p1 = {d.id for d in page1}
        ids_p2 = {d.id for d in page2}
        assert ids_p1.isdisjoint(ids_p2)

    @staticmethod
    @pytest.mark.asyncio
    async def test_list_user_scopes(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        scopes = await idx.list_user_scopes()
        assert (_UID, _SID) in scopes

    @staticmethod
    @pytest.mark.asyncio
    async def test_timestamp_string_to_float_conversion(kv, vec, emb):
        """Old KV stores timestamp as string, read back as datetime."""
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        doc = await idx.get_by_id(_UID, _SID, _make_id(1))
        assert isinstance(doc.timestamp, datetime)
        assert doc.timestamp.tzinfo is not None


# ===========================================================================
#  Phase 2 continued: write / delete through SimpleMemoryIndex
# ===========================================================================


class TestSimpleMemoryIndexWriteOperations:
    """Verify SimpleMemoryIndex can add and delete old-format data."""

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_new_memory(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        new_doc = MemoryDoc(
            id=_make_id(4),
            text="Diana studies Rust",
            type=_MEM_TYPE,
            timestamp=datetime.now(timezone.utc).astimezone(),
            fields={"source_id": "msg_4"},
        )
        await idx.add_memories(_UID, _SID, [new_doc])

        doc = await idx.get_by_id(_UID, _SID, _make_id(4))
        assert doc is not None
        assert doc.text == "Diana studies Rust"
        assert doc.fields.get("source_id") == "msg_4"

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_does_not_corrupt_existing(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        await idx.add_memories(_UID, _SID, [MemoryDoc(
            id=_make_id(4), text="New", type=_MEM_TYPE,
            timestamp=datetime.now(timezone.utc).astimezone(),
        )])

        old = await idx.get_by_id(_UID, _SID, _make_id(1))
        assert old is not None
        assert old.text == "Alice likes Python"

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_single_memory(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        await idx.delete_memories(_UID, _SID, [_make_id(1)])

        assert await idx.get_by_id(_UID, _SID, _make_id(1)) is None
        remaining = await idx.list_memories(_UID, _SID, 0, 100)
        assert len(remaining) == 2
        assert all(d.id != _make_id(1) for d in remaining)

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_multiple_memories(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        await idx.delete_memories(_UID, _SID, [_make_id(1), _make_id(2)])

        remaining = await idx.list_memories(_UID, _SID, 0, 100)
        assert len(remaining) == 1
        assert remaining[0].text == "Charlie works on AI"

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_by_user_and_scope(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        await idx.delete_by_user_and_scope(_UID, _SID)

        assert await idx.list_memories(_UID, _SID, 0, 100) == []
        assert await idx.get_by_id(_UID, _SID, _make_id(1)) is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_by_user(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        await idx.delete_by_user(_UID)

        assert await idx.list_memories(_UID, _SID, 0, 100) == []
        # Vector collections should be gone
        cols = await vec.list_collection_names()
        assert not any(_UID in c for c in cols)

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_by_scope(kv, vec, emb):
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        await idx.delete_by_scope(_SID)

        assert await idx.list_memories(_UID, _SID, 0, 100) == []
        cols = await vec.list_collection_names()
        assert not any(_SID in c for c in cols)

    @staticmethod
    @pytest.mark.asyncio
    async def test_upsert_via_delete_then_add(kv, vec, emb):
        """Updating a doc with an existing ID requires explicit delete then add."""
        await _write_via_old_framework(kv, vec, emb)
        idx = SimpleMemoryIndex(kv, vec, emb)

        updated = MemoryDoc(
            id=_make_id(1),
            text="Alice now prefers Rust",
            type=_MEM_TYPE,
            timestamp=datetime.now(timezone.utc).astimezone(),
        )
        await idx.delete_memories(_UID, _SID, [_make_id(1)])
        await idx.add_memories(_UID, _SID, [updated])

        doc = await idx.get_by_id(_UID, _SID, _make_id(1))
        assert doc.text == "Alice now prefers Rust"

        # Total count stays the same
        all_docs = await idx.list_memories(_UID, _SID, 0, 100)
        assert len(all_docs) == 3

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_memories_clears_old_type_indexes_when_mem_type_changes(kv, vec, emb):
        """A same-id upsert with a new type leaves no stale type index or vector."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        mem_id = _make_id(1)
        ts = datetime.now(timezone.utc).astimezone()

        await idx.add_memories(_UID, _SID, [
            MemoryDoc(id=mem_id, text="first version", type="semantic", timestamp=ts),
        ])
        await idx.add_memories(_UID, _SID, [
            MemoryDoc(id=mem_id, text="second version", type="episodic", timestamp=ts),
        ])

        # The old per-type index no longer points at the id; the global index still does.
        assert await kv.get(f"UMD/{_UID}/{_SID}/semantic/ids") is None
        assert await kv.get(f"UMD/{_UID}/{_SID}/ids") == mem_id.encode()

        # The old collection no longer returns it, and untyped search has no duplicate.
        assert await idx.search(_UID, _SID, "version", mem_types=["semantic"], top_k=5) == []
        all_hits = await idx.search(_UID, _SID, "version", mem_types=None, top_k=5)
        assert len(all_hits) == 1
        assert all_hits[0][0].id == mem_id
        assert all_hits[0][0].type == "episodic"


# ===========================================================================
#  Phase 3: SimpleMemoryIndex with AesStorageCodec
# ===========================================================================

_CODEC_UID = "codec_user"
_CODEC_SID = "codec_scope"
_CODEC_TYPE = "user_profile"


def _register_codec(codec_key):
    crypt = AesGcmCrypt()
    CryptUtils.register_crypt(CryptUtils.AES_GCM_CRYPT_NAME, crypt)
    return AesStorageCodec(codec_key)


class TestSimpleMemoryIndexWithCodec:
    """Verify SimpleMemoryIndex encrypts/decrypts ``text`` field via codec."""

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_then_search_with_codec(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="sensitive data", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        results = await idx.search(_CODEC_UID, _CODEC_SID, "sensitive", top_k=1)
        assert len(results) == 1
        assert results[0][0].text == "sensitive data"

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_then_get_by_id_with_codec(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="confidential", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        result = await idx.get_by_id(_CODEC_UID, _CODEC_SID, "m1")
        assert result is not None
        assert result.text == "confidential"

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_then_list_memories_with_codec(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        ids = [f"test{i:022d}" for i in range(3)]
        ts = datetime.now(timezone.utc).astimezone()
        docs = [
            MemoryDoc(id=ids[i], text=f"data_{i}", type=_CODEC_TYPE, timestamp=ts)
            for i in range(3)
        ]
        await idx.add_memories(_CODEC_UID, _CODEC_SID, docs)

        for i in range(3):
            doc = await idx.get_by_id(_CODEC_UID, _CODEC_SID, ids[i])
            assert doc is not None
            assert doc.text == f"data_{i}"

    @staticmethod
    @pytest.mark.asyncio
    async def test_kv_stores_encrypted_with_codec(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        plaintext = "top secret"
        doc = MemoryDoc(id="m1", text=plaintext, type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        raw_data = await kv.get_by_prefix("UMD")
        raw_bytes = None
        for raw in raw_data.values():
            raw_bytes = raw
            break
        assert raw_bytes is not None
        decoded = raw_bytes.decode("utf-8") if isinstance(raw_bytes, bytes) else raw_bytes
        kv_json = json.loads(decoded)
        assert kv_json["mem"] != plaintext

    @staticmethod
    @pytest.mark.asyncio
    async def test_other_fields_not_encrypted(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="secret", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone(),
                        fields={"source_id": "src_1"})
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        raw_data = await kv.get_by_prefix("UMD")
        raw_bytes = None
        for raw in raw_data.values():
            raw_bytes = raw
            break
        decoded = raw_bytes.decode("utf-8") if isinstance(raw_bytes, bytes) else raw_bytes
        kv_json = json.loads(decoded)
        assert kv_json["id"] == "m1"
        assert kv_json["mem_type"] == _CODEC_TYPE

    @staticmethod
    @pytest.mark.asyncio
    async def test_id_tracking_plaintext(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="data", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        ids_raw = await kv.get(f"UMD/{_CODEC_UID}/{_CODEC_SID}/ids")
        assert ids_raw is not None

    @staticmethod
    @pytest.mark.asyncio
    async def test_without_codec_plaintext(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)

        doc = MemoryDoc(id="m1", text="plain data", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        raw_data = await kv.get_by_prefix("UMD")
        raw_bytes = None
        for raw in raw_data.values():
            raw_bytes = raw
            break
        decoded = raw_bytes.decode("utf-8") if isinstance(raw_bytes, bytes) else raw_bytes
        kv_json = json.loads(decoded)
        assert kv_json["mem"] == "plain data"

    @staticmethod
    @pytest.mark.asyncio
    async def test_search_without_codec_still_works(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)

        doc = MemoryDoc(id="m1", text="open data", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        results = await idx.search(_CODEC_UID, _CODEC_SID, "open", top_k=1)
        assert len(results) == 1
        assert results[0][0].text == "open data"

    @staticmethod
    @pytest.mark.asyncio
    async def test_update_memories_with_codec(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="old text", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        updated = MemoryDoc(id="m1", text="new text", type=_CODEC_TYPE,
                            timestamp=datetime.now(timezone.utc).astimezone())
        await idx.update_memories(_CODEC_UID, _CODEC_SID, [updated])

        result = await idx.get_by_id(_CODEC_UID, _CODEC_SID, "m1")
        assert result.text == "new text"

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_memories_with_codec(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="to delete", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])
        await idx.delete_memories(_CODEC_UID, _CODEC_SID, ["m1"])

        result = await idx.get_by_id(_CODEC_UID, _CODEC_SID, "m1")
        assert result is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_memories_extracts_mem_type_from_encrypted(kv, vec, emb, crypto_key):
        codec = _register_codec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="delete me", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        await idx.delete_memories(_CODEC_UID, _CODEC_SID, ["m1"])
        result = await idx.get_by_id(_CODEC_UID, _CODEC_SID, "m1")
        assert result is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_codec_decode_failure_fallback(kv, vec, emb, crypto_key):
        crypt = AesGcmCrypt()
        CryptUtils.register_crypt(CryptUtils.AES_GCM_CRYPT_NAME, crypt)
        codec = AesStorageCodec(crypto_key)
        idx = SimpleMemoryIndex(kv, vec, emb)
        idx.set_storage_codec(codec)

        doc = MemoryDoc(id="m1", text="legacy plain", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_CODEC_UID, _CODEC_SID, [doc])

        original_decrypt = crypt.decrypt
        crypt.decrypt = MagicMock(side_effect=RuntimeError("decrypt failure"))
        try:
            result = await idx.search(_CODEC_UID, _CODEC_SID, "legacy", top_k=1)
            assert len(result) == 1
        finally:
            crypt.decrypt = original_decrypt


class TestSimpleMemoryIndexCorruptRecords:
    """A corrupt (invalid or non-object JSON) record degrades to skip/None, never breaks the index."""

    @staticmethod
    @pytest.mark.asyncio
    async def test_get_by_id_invalid_json_returns_none(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        await kv.set(f"UMD/{_UID}/{_SID}/bad_id", "{not-json")
        assert await idx.get_by_id(_UID, _SID, "bad_id") is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_get_by_id_non_object_json_returns_none(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        await kv.set(f"UMD/{_UID}/{_SID}/bad_id", json.dumps([1, 2, 3]))
        assert await idx.get_by_id(_UID, _SID, "bad_id") is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_list_memories_skips_corrupt_records(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        good_id = _make_id(1)
        bad_id = "bbbbbbbbbbbbbbbbbbbbbbbb"
        doc = MemoryDoc(id=good_id, text="fine", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_UID, _SID, [doc])
        await kv.set(idx._kv_mem_key(_UID, _SID, bad_id), json.dumps([1, 2, 3]))
        ids_raw = await kv.get(f"UMD/{_UID}/{_SID}/ids")
        ids_val = ids_raw.decode("utf-8") if isinstance(ids_raw, bytes) else ids_raw
        await kv.set(f"UMD/{_UID}/{_SID}/ids", ids_val + bad_id)

        docs = await idx.list_memories(_UID, _SID)
        assert [d.id for d in docs] == [good_id]

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_memories_removes_corrupt_record(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        await kv.set(f"UMD/{_UID}/{_SID}/bad_id", json.dumps([1, 2, 3]))
        await idx.delete_memories(_UID, _SID, ["bad_id"])
        assert await kv.get(f"UMD/{_UID}/{_SID}/bad_id") is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_search_skips_corrupt_records(kv, vec, emb):
        """Vector hits whose KV payload is corrupt are skipped; good hits survive."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        good_id, bad_id = _make_id(1), _make_id(2)
        docs = [
            MemoryDoc(id=good_id, text="fine text", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
            MemoryDoc(id=bad_id, text="will corrupt", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
        ]
        await idx.add_memories(_UID, _SID, docs)
        await kv.set(idx._kv_mem_key(_UID, _SID, bad_id), json.dumps([1, 2, 3]))

        results = await idx.search(_UID, _SID, "will corrupt", top_k=5)
        assert all(doc.id != bad_id for doc, _ in results)
        assert any(doc.id == good_id for doc, _ in results)

    @staticmethod
    @pytest.mark.asyncio
    async def test_get_by_id_non_utf8_bytes_returns_none(kv, vec, emb):
        """Non-UTF-8 bytes (e.g. truncated multi-byte writes) degrade to None, not UnicodeDecodeError."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        await kv.set(f"UMD/{_UID}/{_SID}/bad_id", b"\xff\xfe\x00corrupt")
        assert await idx.get_by_id(_UID, _SID, "bad_id") is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_list_memories_skips_non_utf8_records(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        good_id = _make_id(1)
        bad_id = "bbbbbbbbbbbbbbbbbbbbbbbb"
        doc = MemoryDoc(id=good_id, text="fine", type=_CODEC_TYPE,
                        timestamp=datetime.now(timezone.utc).astimezone())
        await idx.add_memories(_UID, _SID, [doc])
        await kv.set(idx._kv_mem_key(_UID, _SID, bad_id), b"\xff\xfe\x00corrupt")
        ids_raw = await kv.get(f"UMD/{_UID}/{_SID}/ids")
        ids_val = ids_raw.decode("utf-8") if isinstance(ids_raw, bytes) else ids_raw
        await kv.set(f"UMD/{_UID}/{_SID}/ids", ids_val + bad_id)

        docs = await idx.list_memories(_UID, _SID)
        assert [d.id for d in docs] == [good_id]

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_memories_removes_non_utf8_record(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        await kv.set(f"UMD/{_UID}/{_SID}/bad_id", b"\xff\xfe\x00corrupt")
        await idx.delete_memories(_UID, _SID, ["bad_id"])
        assert await kv.get(f"UMD/{_UID}/{_SID}/bad_id") is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_search_skips_non_utf8_records(kv, vec, emb):
        """Vector hits whose KV payload is non-UTF-8 bytes are skipped; good hits survive."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        good_id, bad_id = _make_id(1), _make_id(2)
        docs = [
            MemoryDoc(id=good_id, text="fine text", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
            MemoryDoc(id=bad_id, text="will corrupt", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
        ]
        await idx.add_memories(_UID, _SID, docs)
        await kv.set(idx._kv_mem_key(_UID, _SID, bad_id), b"\xff\xfe\x00corrupt")

        results = await idx.search(_UID, _SID, "will corrupt", top_k=5)
        assert all(doc.id != bad_id for doc, _ in results)
        assert any(doc.id == good_id for doc, _ in results)

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_memories_removes_invalid_json_record(kv, vec, emb):
        """Invalid JSON payload in delete path is logged as invalid JSON and still removed."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        await kv.set(f"UMD/{_UID}/{_SID}/bad_id", "{not-json")
        await idx.delete_memories(_UID, _SID, ["bad_id"])
        assert await kv.get(f"UMD/{_UID}/{_SID}/bad_id") is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_list_memories_skips_wrong_field_type(kv, vec, emb):
        """A valid-JSON record with a wrong-typed field (``mem`` as a number)
        must not abort the whole listing; healthy records still come back."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        good_id, bad_id = _make_id(1), _make_id(2)
        docs = [
            MemoryDoc(id=good_id, text="fine text", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
            MemoryDoc(id=bad_id, text="will corrupt", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
        ]
        await idx.add_memories(_UID, _SID, docs)
        await kv.set(idx._kv_mem_key(_UID, _SID, bad_id), json.dumps(
            {"id": bad_id, "mem": 123, "mem_type": _MEM_TYPE, "timestamp": "2026-01-01 00:00:00"}))

        results = await idx.list_memories(_UID, _SID)
        assert [d.id for d in results] == [good_id]

    @staticmethod
    @pytest.mark.asyncio
    async def test_search_skips_wrong_field_type(kv, vec, emb):
        """Vector hits whose record carries a wrong-typed field are skipped; good hits survive."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        good_id, bad_id = _make_id(1), _make_id(2)
        docs = [
            MemoryDoc(id=good_id, text="fine text", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
            MemoryDoc(id=bad_id, text="will corrupt", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
        ]
        await idx.add_memories(_UID, _SID, docs)
        await kv.set(idx._kv_mem_key(_UID, _SID, bad_id), json.dumps(
            {"id": bad_id, "mem": ["array"], "mem_type": _MEM_TYPE, "timestamp": "2026-01-01 00:00:00"}))

        results = await idx.search(_UID, _SID, "will corrupt", top_k=5)
        assert all(doc.id != bad_id for doc, _ in results)
        assert any(doc.id == good_id for doc, _ in results)

    @staticmethod
    @pytest.mark.asyncio
    async def test_get_by_id_wrong_field_type_returns_none(kv, vec, emb):
        """A record whose fields fail MemoryDoc validation degrades to None instead of raising."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        await kv.set(idx._kv_mem_key(_UID, _SID, "bad_id"), json.dumps(
            {"id": "bad_id", "mem": 123, "mem_type": _MEM_TYPE, "timestamp": "2026-01-01 00:00:00"}))
        assert await idx.get_by_id(_UID, _SID, "bad_id") is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_list_memories_keeps_pathological_timestamp_with_stable_sentinel(kv, vec, emb):
        """An out-of-range numeric timestamp must not abort the batch listing,
        and the record itself survives: semantic split with the corrupt-record
        handling — structurally broken fields skip the record (see
        TestSimpleMemoryIndexCorruptRecords), while numeric-but-unusable
        timestamps degrade to the stable epoch sentinel so the content stays
        readable with a forensic timestamp_raw field."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        good_id, bad_id = _make_id(1), _make_id(2)
        docs = [
            MemoryDoc(id=good_id, text="fine text", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
            MemoryDoc(id=bad_id, text="will corrupt", type=_CODEC_TYPE,
                      timestamp=datetime.now(timezone.utc).astimezone()),
        ]
        await idx.add_memories(_UID, _SID, docs)
        await kv.set(idx._kv_mem_key(_UID, _SID, bad_id), json.dumps(
            {"id": bad_id, "mem": "x", "mem_type": _MEM_TYPE, "timestamp": 1e308}))

        results = await idx.list_memories(_UID, _SID)
        ids = [d.id for d in results]
        assert good_id in ids and bad_id in ids
        bad_doc = next(d for d in results if d.id == bad_id)
        assert bad_doc.timestamp == datetime.fromtimestamp(0, tz=timezone.utc)
        assert bad_doc.fields["timestamp_raw"] == 1e308


class TestSimpleMemoryIndexCorruptTrackingIndex:
    """A corrupt tracking-index payload must never be silently rewritten or deleted.

    Appending to a corrupt index would overwrite it with only the new ID (old IDs
    vanish) and removing from it could delete the original key; the index refuses
    to degrade and raises instead, keeping the original bytes for repair.
    """

    @staticmethod
    def _corrupt_ids_bytes() -> bytes:
        return _make_id(1).encode("utf-8") + b"\xff"

    @staticmethod
    def _new_doc() -> MemoryDoc:
        return MemoryDoc(id=_make_id(2), text="Diana studies Rust", type=_MEM_TYPE,
                         timestamp=datetime.now(timezone.utc).astimezone())

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_memories_refuses_corrupt_global_ids(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        ids_key = f"UMD/{_UID}/{_SID}/ids"
        corrupt = TestSimpleMemoryIndexCorruptTrackingIndex._corrupt_ids_bytes()
        await kv.set(ids_key, corrupt)

        with pytest.raises(BaseError):
            await idx.add_memories(_UID, _SID, [TestSimpleMemoryIndexCorruptTrackingIndex._new_doc()])

        assert await kv.get(ids_key) == corrupt

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_memories_refuses_corrupt_type_ids(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        tkey = f"UMD/{_UID}/{_SID}/{_MEM_TYPE}/ids"
        corrupt = TestSimpleMemoryIndexCorruptTrackingIndex._corrupt_ids_bytes()
        await kv.set(tkey, corrupt)

        with pytest.raises(BaseError):
            await idx.add_memories(_UID, _SID, [TestSimpleMemoryIndexCorruptTrackingIndex._new_doc()])

        assert await kv.get(tkey) == corrupt

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_memories_refuses_corrupt_global_ids(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        ids_key = f"UMD/{_UID}/{_SID}/ids"
        corrupt = TestSimpleMemoryIndexCorruptTrackingIndex._corrupt_ids_bytes()
        await kv.set(ids_key, corrupt)

        with pytest.raises(BaseError):
            await idx.delete_memories(_UID, _SID, [_make_id(1)])

        assert await kv.get(ids_key) == corrupt

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_memories_refuses_corrupt_type_ids(kv, vec, emb):
        idx = SimpleMemoryIndex(kv, vec, emb)
        tkey = f"UMD/{_UID}/{_SID}/{_MEM_TYPE}/ids"
        corrupt = TestSimpleMemoryIndexCorruptTrackingIndex._corrupt_ids_bytes()
        await kv.set(idx._kv_mem_key(_UID, _SID, _make_id(1)), json.dumps(
            {"id": _make_id(1), "mem": "x", "mem_type": _MEM_TYPE, "timestamp": "2026-01-01 00:00:00"}))
        await kv.set(tkey, corrupt)

        with pytest.raises(BaseError):
            await idx.delete_memories(_UID, _SID, [_make_id(1)])

        assert await kv.get(tkey) == corrupt

    @staticmethod
    @pytest.mark.asyncio
    async def test_delete_corrupt_payload_cleans_dangling_type_ids(kv, vec, emb):
        """A corrupt record hides its mem_type; deletion must still scrub the id
        from the per-type tracking index instead of leaving a dangling entry."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        mid = _make_id(1)
        ids_key = f"UMD/{_UID}/{_SID}/ids"
        tkey = f"UMD/{_UID}/{_SID}/{_MEM_TYPE}/ids"
        await kv.set(ids_key, mid.encode("utf-8"))
        await kv.set(tkey, mid.encode("utf-8"))
        await kv.set(idx._kv_mem_key(_UID, _SID, mid), b"\xff\xfe\x00corrupt")

        await idx.delete_memories(_UID, _SID, [mid])

        assert await kv.get(ids_key) is None
        assert await kv.get(tkey) is None
        assert await kv.get(idx._kv_mem_key(_UID, _SID, mid)) is None

    @staticmethod
    @pytest.mark.asyncio
    async def test_add_memories_resume_after_index_repair(kv, vec, emb):
        """Documented recovery path: repair the corrupted key, then writes converge
        and the intact old ID stays tracked alongside the new one."""
        idx = SimpleMemoryIndex(kv, vec, emb)
        ids_key = f"UMD/{_UID}/{_SID}/ids"
        corrupt = TestSimpleMemoryIndexCorruptTrackingIndex._corrupt_ids_bytes()
        await kv.set(ids_key, corrupt)
        doc = TestSimpleMemoryIndexCorruptTrackingIndex._new_doc()

        with pytest.raises(BaseError):
            await idx.add_memories(_UID, _SID, [doc])

        await kv.set(ids_key, _make_id(1).encode("utf-8"))
        await idx.add_memories(_UID, _SID, [doc])
        ids_raw = await kv.get(ids_key)
        ids_val = ids_raw.decode("utf-8") if isinstance(ids_raw, bytes) else ids_raw
        assert ids_val == _make_id(1) + _make_id(2)


class TestKVDataToMemoryDocTimestamps:
    """Corrupted numeric timestamps must not crash the read-back path."""

    @staticmethod
    def test_millisecond_timestamp_is_recovered():
        """A timestamp stored in milliseconds is losslessly recoverable (/1000)."""
        doc = SimpleMemoryIndex._kv_data_to_memory_doc({"timestamp": 1700000000000}, "m1")
        assert doc.timestamp == datetime.fromtimestamp(1700000000, tz=timezone.utc)
        assert "timestamp_raw" not in doc.fields

    @staticmethod
    def test_out_of_range_timestamp_falls_back_to_stable_epoch():
        # Truly unreadable numerics (e.g. 1e15 ms => ~year 33000 in seconds)
        # fall back to a stable epoch sentinel, not now(): list_memories sorts
        # by timestamp, so a per-read now() would float the dirty record above
        # every real memory with an ever-changing value.
        doc = SimpleMemoryIndex._kv_data_to_memory_doc({"timestamp": 1e15}, "m1")
        assert isinstance(doc.timestamp, datetime)
        assert doc.timestamp.tzinfo is not None
        assert doc.timestamp == datetime.fromtimestamp(0, tz=timezone.utc)
        assert doc.fields["timestamp_raw"] == 1e15

    @staticmethod
    def test_sentinel_timestamp_is_stable_across_reads():
        """The fallback must not change between reads (dedup / incremental sync)."""
        first = SimpleMemoryIndex._kv_data_to_memory_doc({"timestamp": 1e15}, "m1").timestamp
        second = SimpleMemoryIndex._kv_data_to_memory_doc({"timestamp": 1e15}, "m1").timestamp
        assert first == second

    @staticmethod
    def test_bool_timestamp_keeps_stable_sentinel():
        # bool is an int subclass and lands in the numeric branch: True/False
        # resolve to the same stable epoch-adjacent sentinel as before, never
        # to a per-read now() that would float the record above real memories.
        doc_true = SimpleMemoryIndex._kv_data_to_memory_doc({"timestamp": True}, "m1")
        doc_false = SimpleMemoryIndex._kv_data_to_memory_doc({"timestamp": False}, "m2")
        assert doc_true.timestamp == datetime.fromtimestamp(1, tz=timezone.utc)
        assert doc_false.timestamp == datetime.fromtimestamp(0, tz=timezone.utc)

    @staticmethod
    def test_valid_numeric_timestamp_still_converts():
        doc = SimpleMemoryIndex._kv_data_to_memory_doc({"timestamp": 1700000000}, "m1")
        assert doc.timestamp == datetime.fromtimestamp(1700000000, tz=timezone.utc)


if __name__ == "__main__":
    pytest.main([__file__])


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "index_kind"), [
    ("add", "global"), ("add", "old_type"), ("add", "new_type"),
    ("update", "global"), ("update", "old_type"), ("update", "new_type"),
    ("delete", "global"), ("delete", "old_type"),
])
async def test_corrupt_tracking_preflight_preserves_all_legacy_data(
    kv: InMemoryKVStore,
    vec: _MemVectorStore,
    emb: FakeEmbedding,
    operation: str,
    index_kind: str,
) -> None:
    """Reject the whole batch before mutation; repair then retry remains possible."""
    import copy

    await _write_via_old_framework(kv, vec, emb)
    idx = SimpleMemoryIndex(kv, vec, emb)
    key = idx._kv_ids_key(_UID, _SID, {
        "global": None, "old_type": _MEM_TYPE, "new_type": "replacement",
    }[index_kind])
    if operation == "add" and index_kind == "old_type":
        target_type = _MEM_TYPE
    else:
        target_type = "replacement"
    original = await kv.get(key)
    await kv.set(key, b"\xffbroken-index")
    before_kv = await kv.get_by_prefix("UMD/")
    before_vectors = copy.deepcopy(vec._docs)
    doc = MemoryDoc(id=_OLD_RECORDS[0][0], text="updated", type=target_type)
    if operation == "add":
        action = idx.add_memories(_UID, _SID, [doc])
    elif operation == "update":
        action = idx.update_memories(_UID, _SID, [doc])
    else:
        action = idx.delete_memories(_UID, _SID, [doc.id])
    with pytest.raises(BaseError):
        await action
    assert await kv.get_by_prefix("UMD/") == before_kv
    assert vec._docs == before_vectors
    assert (await idx.get_by_id(_UID, _SID, doc.id)).text == _OLD_RECORDS[0][1]
    if original is None:
        await kv.delete(key)
    else:
        await kv.set(key, original)
    if operation == "delete":
        await idx.delete_memories(_UID, _SID, [doc.id])
        assert await idx.get_by_id(_UID, _SID, doc.id) is None
    else:
        await getattr(idx, operation + "_memories")(_UID, _SID, [doc])
        assert (await idx.get_by_id(_UID, _SID, doc.id)).text == "updated"


@pytest.mark.asyncio
async def test_missing_id_delete_ignores_unrelated_corrupt_type_and_deletes_healthy_batch(
    kv: InMemoryKVStore,
    vec: _MemVectorStore,
    emb: FakeEmbedding,
) -> None:
    """Missing IDs need global cleanup, whereas corrupt records need type recovery."""
    await _write_via_old_framework(kv, vec, emb)
    idx = SimpleMemoryIndex(kv, vec, emb)
    unrelated_key = idx._kv_ids_key(_UID, _SID, "unrelated")
    await kv.set(unrelated_key, b"\xffunrelated")
    missing = _make_id(999)
    await idx.delete_memories(_UID, _SID, [missing, _OLD_RECORDS[0][0]])
    assert await kv.get(unrelated_key) == b"\xffunrelated"
    assert await idx.get_by_id(_UID, _SID, _OLD_RECORDS[0][0]) is None
    assert await idx.get_by_id(_UID, _SID, _OLD_RECORDS[1][0]) is not None
    collection = idx._get_collection_name(_UID, _SID, _MEM_TYPE)
    assert _OLD_RECORDS[0][0] not in [doc["id"] for doc in vec._docs[collection]]
    await idx.delete_memories(_UID, _SID, [missing])
    assert await kv.get(unrelated_key) == b"\xffunrelated"


class TestSimpleMemoryIndexVariableLengthIds:
    """Ensure non-24-char IDs round-trip cleanly alongside legacy 24-char IDs."""

    @pytest.mark.asyncio
    async def test_single_long_and_short_ids_are_listed(
        self, kv: InMemoryKVStore, vec: _MemVectorStore, emb: FakeEmbedding
    ) -> None:
        idx = SimpleMemoryIndex(kv, vec, emb)
        long_id = "note-" + "m" * 29
        short_id = "qa-1"
        await idx.add_memories(
            "user-long", _SID, [MemoryDoc(id=long_id, text="long note", type="episodic_memory")]
        )
        await idx.add_memories(
            "user-short", _SID, [MemoryDoc(id=short_id, text="short note", type="episodic_memory")]
        )

        listed_long = await idx.list_memories("user-long", _SID)
        listed_short = await idx.list_memories("user-short", _SID)
        assert [doc.id for doc in listed_long] == [long_id]
        assert [doc.id for doc in listed_short] == [short_id]

        await idx.delete_memories("user-long", _SID, [long_id])
        assert await idx.list_memories("user-long", _SID) == []
        assert await kv.get(idx._kv_ids_key("user-long", _SID)) is None

    @pytest.mark.asyncio
    async def test_mixed_legacy_and_variable_length_ids_roundtrip_and_delete(
        self, kv: InMemoryKVStore, vec: _MemVectorStore, emb: FakeEmbedding
    ) -> None:
        idx = SimpleMemoryIndex(kv, vec, emb)
        legacy_a = _make_id(1)
        legacy_b = _make_id(2)
        long_id = "note-" + "x" * 29
        short_id = "s1"

        # Two legacy 24-char IDs stay byte-compatible with the old fixed-width layout.
        await idx.add_memories(
            _UID, _SID,
            [
                MemoryDoc(id=legacy_a, text="a", type="episodic_memory"),
                MemoryDoc(id=legacy_b, text="b", type="episodic_memory"),
            ],
        )
        assert await kv.get(idx._kv_ids_key(_UID, _SID)) == (legacy_a + legacy_b).encode("utf-8")

        # Appending non-24-char IDs upgrades the tracking key seamlessly.
        await idx.add_memories(
            _UID, _SID,
            [
                MemoryDoc(id=long_id, text="long", type="episodic_memory"),
                MemoryDoc(id=short_id, text="short", type="episodic_memory"),
            ],
        )
        assert {doc.id for doc in await idx.list_memories(_UID, _SID)} == {
            legacy_a, legacy_b, long_id, short_id,
        }

        # Deleting legacy and long entries keeps the remaining short ID readable.
        await idx.delete_memories(_UID, _SID, [legacy_a, legacy_b, long_id])
        assert [doc.id for doc in await idx.list_memories(_UID, _SID)] == [short_id]

        # Updating a non-24-char ID to a new type migrates both tracking indexes.
        await idx.update_memories(
            _UID, _SID, [MemoryDoc(id=short_id, text="short-v2", type="semantic")]
        )
        assert [doc.id for doc in await idx.list_memories(_UID, _SID, mem_types=["semantic"])] == [short_id]
        assert await idx.list_memories(_UID, _SID, mem_types=["episodic_memory"]) == []
        assert (await idx.get_by_id(_UID, _SID, short_id)).text == "short-v2"

    @pytest.mark.asyncio
    async def test_rejects_id_containing_delimiter_without_partial_write(
        self, kv: InMemoryKVStore, vec: _MemVectorStore, emb: FakeEmbedding
    ) -> None:
        idx = SimpleMemoryIndex(kv, vec, emb)
        bad_id = f"bad{SimpleMemoryIndex._ID_DELIMITER}id"
        with pytest.raises(BaseError):
            await idx.add_memories(
                _UID, _SID, [MemoryDoc(id=bad_id, text="bad", type="episodic_memory")]
            )
        assert await idx.get_by_id(_UID, _SID, bad_id) is None
        assert await kv.get(idx._kv_ids_key(_UID, _SID)) is None

    @pytest.mark.asyncio
    async def test_update_rejects_mixed_batch_with_delimiter_without_deleting_valid(
        self, kv: InMemoryKVStore, vec: _MemVectorStore, emb: FakeEmbedding
    ) -> None:
        idx = SimpleMemoryIndex(kv, vec, emb)
        valid_id = "valid-note-1"
        bad_id = f"bad{SimpleMemoryIndex._ID_DELIMITER}id"
        await idx.add_memories(
            _UID, _SID, [MemoryDoc(id=valid_id, text="original", type="episodic_memory")]
        )
        with pytest.raises(BaseError):
            await idx.update_memories(
                _UID, _SID,
                [
                    MemoryDoc(id=valid_id, text="updated", type="episodic_memory"),
                    MemoryDoc(id=bad_id, text="bad", type="episodic_memory"),
                ],
            )
        kept = await idx.get_by_id(_UID, _SID, valid_id)
        assert kept is not None and kept.text == "original"
        assert [doc.id for doc in await idx.list_memories(_UID, _SID)] == [valid_id]
