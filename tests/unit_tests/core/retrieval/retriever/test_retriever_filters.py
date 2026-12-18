# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for metadata filter propagation across retrievers."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.retrieval.common.config import RetrievalConfig
from openjiuwen.core.retrieval.common.retrieval_result import RetrievalResult, SearchResult
from openjiuwen.core.retrieval.retriever.agentic_retriever import AgenticRetriever
from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever, TripleBeamSearch
from openjiuwen.core.retrieval.retriever.hybrid_retriever import HybridRetriever
from openjiuwen.core.retrieval.retriever.sparse_retriever import SparseRetriever
from openjiuwen.core.retrieval.retriever.vector_retriever import VectorRetriever
from openjiuwen.core.retrieval.simple_knowledge_base import SimpleKnowledgeBase

_SAMPLE_FILTER = {"tenant": "acme", "lang": "en"}
_TOP_K = 4
_ALPHA = 0.7


def _make_store(search_results=None, sparse_results=None, hybrid_results=None) -> AsyncMock:
    """Create a mock VectorStore returning configurable SearchResult lists."""
    store = AsyncMock()
    store.search = AsyncMock(return_value=search_results if search_results is not None else [])
    store.sparse_search = AsyncMock(return_value=sparse_results if sparse_results is not None else [])
    store.hybrid_search = AsyncMock(return_value=hybrid_results if hybrid_results is not None else [])
    return store


def _make_embedder() -> AsyncMock:
    """Create a mock Embedding model returning a fixed query vector."""
    embedder = AsyncMock()
    embedder.embed_query = AsyncMock(return_value=[0.1, 0.2, 0.3])
    return embedder


class TestRetrieverFilterPropagation:
    """Verify metadata filters propagate through all retrievers to the vector store."""

    @pytest.mark.asyncio
    async def test_vector_retriever_forwards_filters_and_fallback(self):
        """VectorRetriever forwards filters to search() and BM25 fallback sparse_search()."""
        hit = SearchResult(id="1", text="vector hit", score=0.9, metadata={"doc_id": "d1"})
        store = _make_store(search_results=[hit])
        retriever = VectorRetriever(vector_store=store, embed_model=_make_embedder())

        results = await retriever.retrieve("hello", top_k=_TOP_K, filters=_SAMPLE_FILTER)
        assert len(results) == 1
        assert store.search.await_args.kwargs["filters"] == _SAMPLE_FILTER

        raw = await retriever.retrieve_search_results("hello", top_k=_TOP_K, filters=_SAMPLE_FILTER)
        assert len(raw) == 1
        assert store.search.await_args.kwargs["filters"] == _SAMPLE_FILTER

        # Fallback path when vector search returns empty
        fallback_hit = SearchResult(id="2", text="sparse hit", score=0.6, metadata={"doc_id": "d2"})
        empty_store = _make_store(search_results=[], sparse_results=[fallback_hit])
        fallback_retriever = VectorRetriever(vector_store=empty_store, embed_model=_make_embedder())

        fb_results = await fallback_retriever.retrieve("hello", top_k=_TOP_K, filters=_SAMPLE_FILTER)
        assert len(fb_results) == 1
        assert empty_store.search.await_args.kwargs["filters"] == _SAMPLE_FILTER
        assert empty_store.sparse_search.await_args.kwargs["filters"] == _SAMPLE_FILTER

        fb_raw = await fallback_retriever.retrieve_search_results("hello", top_k=_TOP_K, filters=_SAMPLE_FILTER)
        assert len(fb_raw) == 1
        assert empty_store.sparse_search.await_args.kwargs["filters"] == _SAMPLE_FILTER

    @pytest.mark.asyncio
    async def test_sparse_retriever_forwards_filters(self):
        """SparseRetriever forwards filters to sparse_search() on both APIs."""
        hit = SearchResult(id="1", text="bm25 hit", score=0.8, metadata={"doc_id": "d1"})
        store = _make_store(sparse_results=[hit])
        retriever = SparseRetriever(vector_store=store)

        results = await retriever.retrieve("hello", top_k=_TOP_K, filters=_SAMPLE_FILTER)
        assert len(results) == 1
        assert store.sparse_search.await_args.kwargs["filters"] == _SAMPLE_FILTER

        raw = await retriever.retrieve_search_results("hello", top_k=_TOP_K, filters=_SAMPLE_FILTER)
        assert len(raw) == 1
        assert store.sparse_search.await_args.kwargs["filters"] == _SAMPLE_FILTER

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["hybrid", "vector", "sparse"])
    async def test_hybrid_retriever_forwards_filters_across_modes(self, mode):
        """HybridRetriever forwards filters in hybrid, vector, and sparse modes."""
        hit = SearchResult(id="1", text="hit", score=0.9, metadata={"doc_id": "d1"})
        store = _make_store(search_results=[hit], sparse_results=[hit], hybrid_results=[hit])
        retriever = HybridRetriever(vector_store=store, embed_model=_make_embedder(), alpha=_ALPHA)

        await retriever.retrieve("hello", top_k=_TOP_K, mode=mode, filters=_SAMPLE_FILTER)
        await retriever.retrieve_search_results("hello", top_k=_TOP_K, mode=mode, filters=_SAMPLE_FILTER)

        if mode == "hybrid":
            assert store.hybrid_search.await_count == 2
            assert store.hybrid_search.await_args.kwargs["filters"] == _SAMPLE_FILTER
        elif mode == "vector":
            assert store.search.await_count == 2
            assert store.search.await_args.kwargs["filters"] == _SAMPLE_FILTER
        else:
            assert store.sparse_search.await_count == 2
            assert store.sparse_search.await_args.kwargs["filters"] == _SAMPLE_FILTER

    @pytest.mark.asyncio
    async def test_hybrid_retriever_vector_fallback_forwards_filters(self):
        """HybridRetriever forwards filters to sparse_search when vector search returns empty."""
        hit = SearchResult(id="1", text="fallback", score=0.7, metadata={"doc_id": "d1"})
        store = _make_store(search_results=[], sparse_results=[hit])
        retriever = HybridRetriever(vector_store=store, embed_model=_make_embedder())

        await retriever.retrieve("hello", top_k=_TOP_K, mode="vector", filters=_SAMPLE_FILTER)
        assert store.search.await_args.kwargs["filters"] == _SAMPLE_FILTER
        assert store.sparse_search.await_args.kwargs["filters"] == _SAMPLE_FILTER

        await retriever.retrieve_search_results("hello", top_k=_TOP_K, mode="vector", filters=_SAMPLE_FILTER)
        assert store.sparse_search.await_args.kwargs["filters"] == _SAMPLE_FILTER

    @pytest.mark.asyncio
    async def test_graph_retriever_forwards_filters_to_chunk_and_fallback_retrievers(self):
        """GraphRetriever propagates filters to chunk retrieval and sparse fallback."""
        chunk_retriever = AsyncMock(spec=SparseRetriever)
        chunk_retriever.retrieve = AsyncMock(return_value=[])
        triple_retriever = AsyncMock(spec=SparseRetriever)

        graph_retriever = GraphRetriever(
            chunk_retriever=chunk_retriever,
            triple_retriever=triple_retriever,
        )

        await graph_retriever.retrieve("hello", top_k=_TOP_K, mode="sparse", filters=_SAMPLE_FILTER)

        assert chunk_retriever.retrieve.await_count == 2
        for call in chunk_retriever.retrieve.await_args_list:
            assert call.kwargs["filters"] == _SAMPLE_FILTER

    @pytest.mark.asyncio
    async def test_graph_expansion_enforces_filters_in_beam_search_and_expanded_chunks(self):
        """TripleBeamSearch forwards filters and graph_expansion filters out non-matching chunks."""
        triple_retriever = AsyncMock(spec=HybridRetriever)
        triple_retriever.embed_model = _make_embedder()
        triple_retriever.retrieve = AsyncMock(return_value=[])

        beam_search = TripleBeamSearch(
            retriever=triple_retriever,
            retrieve_mode="hybrid",
            filters=_SAMPLE_FILTER,
        )
        seed_triple = RetrievalResult(
            text="Alice knows Bob",
            score=0.9,
            metadata={"triple": '["Alice", "knows", "Bob"]'},
        )
        await beam_search._search_candidates([seed_triple])  # pylint: disable=protected-access
        assert triple_retriever.retrieve.await_args.kwargs["filters"] == _SAMPLE_FILTER

        allowed_chunk = RetrievalResult(text="same tenant", score=0.8, metadata={"tenant": "acme", "lang": "en"})
        foreign_chunk = RetrievalResult(text="other tenant", score=0.95, metadata={"tenant": "other", "lang": "en"})
        filtered = GraphRetriever._filter_expanded_chunks(  # pylint: disable=protected-access
            [allowed_chunk, foreign_chunk],
            _SAMPLE_FILTER,
        )
        assert [c.text for c in filtered] == ["same tenant"]
        assert not GraphRetriever._filter_expanded_chunks([allowed_chunk], object())  # pylint: disable=protected-access

    @pytest.mark.asyncio
    async def test_agentic_retriever_passes_filters_to_wrapped_retriever(self):
        """AgenticRetriever forwards filters via kwargs to its underlying retriever."""
        base_retriever = AsyncMock()
        base_retriever.index_type = "hybrid"
        base_retriever.retrieve = AsyncMock(
            return_value=[RetrievalResult(text="fact", score=0.9, metadata={"doc_id": "d1"})]
        )
        llm_client = MagicMock()
        llm_client.invoke = AsyncMock(return_value=MagicMock(content="[]"))

        agentic = AgenticRetriever(retriever=base_retriever, llm_client=llm_client, max_iter=1)
        await agentic.retrieve("question", top_k=_TOP_K, filters=_SAMPLE_FILTER)

        base_retriever.retrieve.assert_awaited_once()
        assert base_retriever.retrieve.await_args.kwargs["filters"] == _SAMPLE_FILTER

    @pytest.mark.asyncio
    async def test_simple_knowledge_base_propagates_config_filters_to_vector_store(self):
        """SimpleKnowledgeBase.retrieve forwards RetrievalConfig.filters down to the vector store."""
        hit = SearchResult(id="1", text="scoped doc", score=0.9, metadata={"doc_id": "d1"})
        store = _make_store(hybrid_results=[hit])
        kb = SimpleKnowledgeBase(
            config=MagicMock(kb_id="kb1", index_type="hybrid", use_graph=False),
            vector_store=store,
            embed_model=_make_embedder(),
        )
        cfg = RetrievalConfig(top_k=_TOP_K, filters=_SAMPLE_FILTER, use_graph=False)
        results = await kb.retrieve("hello", config=cfg)

        assert len(results) == 1
        assert store.hybrid_search.await_args.kwargs["filters"] == _SAMPLE_FILTER
