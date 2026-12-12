# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from typing import Any, Dict, List, Optional

import pytest

from openjiuwen.core.retrieval import KnowledgeBaseConfig, RetrievalConfig, SimpleKnowledgeBase
from openjiuwen.core.retrieval.common.retrieval_result import RetrievalResult, SearchResult
from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever
from openjiuwen.core.retrieval.retriever.hybrid_retriever import HybridRetriever
from openjiuwen.core.retrieval.retriever.sparse_retriever import SparseRetriever
from openjiuwen.core.retrieval.retriever.vector_retriever import VectorRetriever

pytestmark = pytest.mark.asyncio

FILTERS = {"tenant": "t1"}


class RecordingVectorStore:
    """Fake vector store that records the filters kwarg of every call."""

    def __init__(self, results: Optional[List[SearchResult]] = None):
        self.calls: List[Dict[str, Any]] = []
        self._results = results or [
            SearchResult(id="c1", text="chunk text", score=0.9, metadata={"doc_id": "d1"}),
        ]

    async def search(self, query_vector=None, top_k=5, **kwargs):
        self.calls.append({"method": "search", "kwargs": kwargs})
        return list(self._results)

    async def sparse_search(self, query_text=None, top_k=5, **kwargs):
        self.calls.append({"method": "sparse_search", "kwargs": kwargs})
        return list(self._results)

    async def hybrid_search(self, query_text=None, query_vector=None, top_k=5, alpha=0.5, **kwargs):
        self.calls.append({"method": "hybrid_search", "kwargs": kwargs})
        return list(self._results)


class FakeEmbedModel:
    async def embed_query(self, query):
        return [0.1, 0.2, 0.3]


def _assert_store_received_filters(store, method, expected):
    matching = [c for c in store.calls if c["method"] == method]
    assert matching, f"store method {method} was never called; calls: {store.calls}"
    received = matching[0]["kwargs"].get("filters", "missing")
    assert received == expected, (
        f"store {method} received filters={received!r}, expected {expected!r} "
        f"(all kwargs: {matching[0]['kwargs']})"
    )


async def test_vector_retriever_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = VectorRetriever(vector_store=store, embed_model=FakeEmbedModel())

    await retriever.retrieve("query", filters=FILTERS)

    _assert_store_received_filters(store, "search", FILTERS)


async def test_sparse_retriever_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = SparseRetriever(vector_store=store)

    await retriever.retrieve("query", filters=FILTERS)

    _assert_store_received_filters(store, "sparse_search", FILTERS)


async def test_hybrid_retriever_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = HybridRetriever(vector_store=store, embed_model=FakeEmbedModel())

    await retriever.retrieve("query", mode="hybrid", filters=FILTERS)

    _assert_store_received_filters(store, "hybrid_search", FILTERS)


async def test_batch_retrieve_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = SparseRetriever(vector_store=store)

    await retriever.batch_retrieve(["query"], filters=FILTERS)

    _assert_store_received_filters(store, "sparse_search", FILTERS)


async def test_simple_knowledge_base_passes_filters_to_retriever_store():
    store = RecordingVectorStore()
    kb = SimpleKnowledgeBase(
        config=KnowledgeBaseConfig(kb_id="kb_filters", index_type="vector"),
        vector_store=store,
        embed_model=FakeEmbedModel(),
    )

    await kb.retrieve("query", config=RetrievalConfig(filters=FILTERS))

    _assert_store_received_filters(store, "search", FILTERS)


class RecordingChunkRetriever:
    """Fake chunk retriever that records the kwargs of every retrieve call."""

    def __init__(self, results: Optional[List[RetrievalResult]] = None):
        self.calls: List[Dict[str, Any]] = []
        self._results = results or []

    async def retrieve(self, query, top_k=5, score_threshold=None, mode="vector", **kwargs):
        self.calls.append({"query": query, "kwargs": kwargs})
        return list(self._results)


async def test_graph_retriever_passes_filters_to_chunk_retriever():
    chunk = RecordingChunkRetriever()
    retriever = GraphRetriever(chunk_retriever=chunk)

    await retriever.retrieve("query", mode="vector", filters=FILTERS)

    assert chunk.calls, "chunk retriever was never called"
    received = chunk.calls[0]["kwargs"].get("filters", "missing")
    assert received == FILTERS, (
        f"chunk retriever received filters={received!r}, expected {FILTERS!r} "
        f"(all kwargs: {chunk.calls[0]['kwargs']})"
    )


async def test_graph_retriever_batch_retrieve_passes_filters_to_chunk_retriever():
    chunk = RecordingChunkRetriever()
    retriever = GraphRetriever(chunk_retriever=chunk)

    await retriever.batch_retrieve(["query"], mode="vector", filters=FILTERS)

    assert chunk.calls, "chunk retriever was never called"
    received = chunk.calls[0]["kwargs"].get("filters", "missing")
    assert received == FILTERS


class _EmptyRecordingVectorStore(RecordingVectorStore):
    """始终返回空结果的记录型 store：``results=[]`` 会被基类的 ``or`` 默认值吞掉。"""

    def __init__(self):
        super().__init__()
        self._results = []


async def test_graph_retriever_sparse_fallback_passes_filters():
    """graph_expansion 的 sparse 空结果回退也必须携带 filters。

    mode='sparse' 且过滤后 chunk 为空时，graph_expansion 会再用未带
    filters 的 SparseRetriever 查一次并直接返回——被 filters 明确排除的
    文档会重新出现（多租户/权限过滤失效）。首次检索与空结果回退的每次
    sparse_search 都必须携带同一 filters。
    """
    store = _EmptyRecordingVectorStore()
    retriever = GraphRetriever(
        vector_store=store,
        chunk_collection="chunks",
        triple_collection="triples",
    )

    await retriever.retrieve("query", mode="sparse", filters=FILTERS)

    sparse_calls = [c for c in store.calls if c["method"] == "sparse_search"]
    assert len(sparse_calls) >= 2, (
        f"expected the empty-result sparse fallback to issue a second sparse_search; "
        f"calls: {store.calls}"
    )
    received = [c["kwargs"].get("filters", "missing") for c in sparse_calls]
    assert all(f == FILTERS for f in received), (
        f"some sparse_search calls dropped filters={received!r}, expected all {FILTERS!r}"
    )


async def test_vector_retriever_search_results_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = VectorRetriever(vector_store=store, embed_model=FakeEmbedModel())

    await retriever.retrieve_search_results("query", filters=FILTERS)

    _assert_store_received_filters(store, "search", FILTERS)


async def test_sparse_retriever_search_results_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = SparseRetriever(vector_store=store)

    await retriever.retrieve_search_results("query", filters=FILTERS)

    _assert_store_received_filters(store, "sparse_search", FILTERS)


async def test_hybrid_retriever_search_results_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = HybridRetriever(vector_store=store, embed_model=FakeEmbedModel())

    await retriever.retrieve_search_results("query", mode="hybrid", filters=FILTERS)

    _assert_store_received_filters(store, "hybrid_search", FILTERS)


async def test_vector_batch_retrieve_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = VectorRetriever(vector_store=store, embed_model=FakeEmbedModel())

    await retriever.batch_retrieve(["query"], filters=FILTERS)

    _assert_store_received_filters(store, "search", FILTERS)


async def test_hybrid_batch_retrieve_passes_filters_to_store():
    store = RecordingVectorStore()
    retriever = HybridRetriever(vector_store=store, embed_model=FakeEmbedModel())

    await retriever.batch_retrieve(["query"], mode="hybrid", filters=FILTERS)

    _assert_store_received_filters(store, "hybrid_search", FILTERS)
