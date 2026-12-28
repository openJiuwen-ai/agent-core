# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for metadata filter propagation and GraphRetriever backfill filtering."""

import inspect
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymilvus import MilvusClient

from openjiuwen.core.foundation.store.query import MatchExpr, eq, gte, in_list
from openjiuwen.core.retrieval import GraphKnowledgeBase, KnowledgeBaseConfig, RetrievalConfig, SearchResult
from openjiuwen.core.retrieval.common.retrieval_result import RetrievalResult
from openjiuwen.core.retrieval.retriever.base import Retriever
from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever
from openjiuwen.core.retrieval.retriever.hybrid_retriever import HybridRetriever
from openjiuwen.core.retrieval.retriever.sparse_retriever import SparseRetriever


def _eval_chroma_where(meta: Dict[str, Any], where: Dict[str, Any]) -> bool:
    """Evaluate a Chroma ``where`` expression against a chunk metadata dict."""
    if not where:
        return True
    if "$and" in where:
        return all(_eval_chroma_where(meta, clause) for clause in where["$and"])
    if "$or" in where:
        return any(_eval_chroma_where(meta, clause) for clause in where["$or"])
    for key, cond in where.items():
        val = meta.get(key)
        if isinstance(cond, dict):
            if not _eval_chroma_op(val, cond):
                return False
        elif val != cond:
            return False
    return True


def _eval_chroma_op(val: Any, cond: Dict[str, Any]) -> bool:
    """Evaluate a single Chroma operator dict such as ``{'$gte': 5}``."""
    for op, target in cond.items():
        if op == "$eq" and val != target:
            return False
        if op == "$ne" and val == target:
            return False
        if op == "$gt" and (val is None or not val > target):
            return False
        if op == "$gte" and (val is None or not val >= target):
            return False
        if op == "$lt" and (val is None or not val < target):
            return False
        if op == "$lte" and (val is None or not val <= target):
            return False
        if op == "$in" and val not in target:
            return False
        if op == "$nin" and val in target:
            return False
    return True


def _eval_chroma_where_doc(doc: str, where_document: Optional[Dict[str, Any]]) -> bool:
    """Evaluate a Chroma ``where_document`` expression against chunk text."""
    if not where_document:
        return True
    if "$and" in where_document:
        return all(_eval_chroma_where_doc(doc, c) for c in where_document["$and"])
    if "$or" in where_document:
        return any(_eval_chroma_where_doc(doc, c) for c in where_document["$or"])
    if "$contains" in where_document:
        return where_document["$contains"] in doc
    if "$not_contains" in where_document:
        return where_document["$not_contains"] not in doc
    return True


class _FakeChromaCollection:
    """In-memory Chroma collection that evaluates ``where`` and ``where_document``."""

    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows
        self.calls: List[Dict[str, Any]] = []

    def get(
        self,
        where: Optional[Dict[str, Any]] = None,
        where_document: Optional[Dict[str, Any]] = None,
        limit: int = 100,
    ) -> Dict[str, List[Any]]:
        self.calls.append({"where": where, "where_document": where_document, "limit": limit})
        matched = [
            row
            for row in self._rows
            if _eval_chroma_where(row["metadata"], where or {})
            and _eval_chroma_where_doc(row["document"], where_document)
        ][:limit]
        return {
            "ids": [r["id"] for r in matched],
            "documents": [r["document"] for r in matched],
            "metadatas": [r["metadata"] for r in matched],
        }


class _FakeChromaClient:
    """Minimal Chroma-compatible client exposing get_collection / list_collections."""

    def __init__(self, collections: Dict[str, _FakeChromaCollection]) -> None:
        self._collections = collections

    def get_collection(self, name: str) -> _FakeChromaCollection:
        return self._collections[name]

    def list_collections(self) -> List[str]:
        return list(self._collections.keys())


def _make_chroma_graph_retriever(chunk_rows: List[Dict[str, Any]]) -> tuple[GraphRetriever, _FakeChromaCollection]:
    """Build a GraphRetriever backed by a fake Chroma chunk store."""
    collection = _FakeChromaCollection(chunk_rows)
    client = _FakeChromaClient({"chunks": collection})
    chunk_store = MagicMock()
    chunk_store.client = client
    chunk_store.collection_name = "chunks"

    chunk_retriever = AsyncMock(spec=HybridRetriever)
    chunk_retriever.vector_store = chunk_store
    triple_retriever = AsyncMock(spec=HybridRetriever)

    retriever = GraphRetriever(chunk_retriever=chunk_retriever, triple_retriever=triple_retriever)
    return retriever, collection


class TestRetrieverFilterPropagation:
    """Verify Retriever base contract and GraphRetriever backend filter enforcement."""

    @staticmethod
    def test_retriever_base_interface_declares_filters():
        """Retriever abstract base methods declare optional filters parameter."""
        retrieve_sig = inspect.signature(Retriever.retrieve)
        search_sig = inspect.signature(Retriever.retrieve_search_results)
        assert "filters" in retrieve_sig.parameters
        assert retrieve_sig.parameters["filters"].default is None
        assert "filters" in search_sig.parameters
        assert search_sig.parameters["filters"].default is None

    @pytest.mark.asyncio
    async def test_graph_expansion_preserves_expansion_when_triples_lack_chunk_filter_fields(self):
        """Chunk filters stay on chunk retrieval/backfill rather than filtering triple schema."""
        chunk_rows = [
            {
                "id": "c_seed",
                "document": "Seed chunk for acme",
                "metadata": {"chunk_id": "c_seed", "doc_id": "d1", "tenant": "acme"},
            },
            {
                "id": "c_expanded_match",
                "document": "Expanded chunk for acme",
                "metadata": {"chunk_id": "c_expanded_match", "doc_id": "d2", "tenant": "acme"},
            },
            {
                "id": "c_expanded_foreign",
                "document": "Expanded chunk for other tenant",
                "metadata": {"chunk_id": "c_expanded_foreign", "doc_id": "d3", "tenant": "other"},
            },
        ]
        graph_retriever, _ = _make_chroma_graph_retriever(chunk_rows)

        # Triples store only doc_id/chunk_id (no tenant metadata field).
        seed_triple = RetrievalResult(
            text="Alice works_at Acme",
            score=0.9,
            chunk_id="c_seed",
            doc_id="d1",
            metadata={"chunk_id": "c_seed", "doc_id": "d1", "triple": '["Alice", "works_at", "Acme"]'},
        )
        expanded_match_triple = RetrievalResult(
            text="Acme builds Rockets",
            score=0.85,
            chunk_id="c_expanded_match",
            doc_id="d2",
            metadata={"chunk_id": "c_expanded_match", "doc_id": "d2", "triple": '["Acme", "builds", "Rockets"]'},
        )
        expanded_foreign_triple = RetrievalResult(
            text="Acme partnered_with OtherCorp",
            score=0.95,
            chunk_id="c_expanded_foreign",
            doc_id="d3",
            metadata={
                "chunk_id": "c_expanded_foreign",
                "doc_id": "d3",
                "triple": '["Acme", "partnered_with", "OtherCorp"]',
            },
        )

        # Simulate a triple retriever that would fail/return empty if chunk metadata filters were applied.
        async def _triple_retrieve(query, top_k=10, mode="hybrid", **kwargs):
            if kwargs.get("filters"):
                return []
            return [expanded_match_triple, expanded_foreign_triple]

        embedder = AsyncMock()
        embedder.embed_documents = AsyncMock(side_effect=lambda texts, **_kw: [[1.0, 0.0] for _ in texts])
        graph_retriever.triple_retriever.embed_model = embedder
        graph_retriever.triple_retriever.retrieve = AsyncMock(side_effect=_triple_retrieve)

        seed_chunk = RetrievalResult(
            text="Seed chunk for acme",
            score=0.9,
            chunk_id="c_seed",
            doc_id="d1",
            metadata={"chunk_id": "c_seed", "doc_id": "d1", "tenant": "acme"},
        )

        expanded = await graph_retriever.graph_expansion(
            query="What does Acme build?",
            chunks=[seed_chunk],
            triples=[seed_triple],
            topk=5,
            mode="hybrid",
            filters={"tenant": "acme"},
            max_length=2,
        )

        # Triple beam search must not receive chunk-only metadata filters.
        assert graph_retriever.triple_retriever.retrieve.await_count >= 1
        for call in graph_retriever.triple_retriever.retrieve.await_args_list:
            assert "filters" not in call.kwargs

        # Matching expanded chunk is preserved; non-matching tenant chunk is excluded at backfill.
        returned_chunk_ids = {c.chunk_id for c in expanded}
        assert "c_seed" in returned_chunk_ids
        assert "c_expanded_match" in returned_chunk_ids
        assert "c_expanded_foreign" not in returned_chunk_ids

    @pytest.mark.asyncio
    async def test_graph_backfill_chroma_supports_dict_operator_and_query_expr(self):
        """Chroma backfill translates dict, Chroma operator dicts, and QueryExpr filters."""
        chunk_rows = [
            {
                "id": "c1",
                "document": "quantum photonics paper",
                "metadata": {"chunk_id": "c1", "doc_id": "d1", "tenant": "acme", "score": 8},
            },
            {
                "id": "c2",
                "document": "quantum computing note",
                "metadata": {"chunk_id": "c2", "doc_id": "d2", "tenant": "acme", "score": 2},
            },
            {
                "id": "c3",
                "document": "classical mechanics guide",
                "metadata": {"chunk_id": "c3", "doc_id": "d3", "tenant": "beta", "score": 9},
            },
        ]
        graph_retriever, _ = _make_chroma_graph_retriever(chunk_rows)
        triples = [
            RetrievalResult(text="t1", score=0.9, chunk_id="c1", metadata={"chunk_id": "c1"}),
            RetrievalResult(text="t2", score=0.8, chunk_id="c2", metadata={"chunk_id": "c2"}),
            RetrievalResult(text="t3", score=0.7, chunk_id="c3", metadata={"chunk_id": "c3"}),
        ]

        # 1. Chroma operator dict (range + logical $or)
        op_res = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters={"score": {"$gte": 5}},
        )
        assert {c.chunk_id for c in op_res} == {"c1", "c3"}

        or_res = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters={"$and": [{"tenant": "acme"}, {"score": {"$gte": 5}}]},
        )
        assert {c.chunk_id for c in or_res} == {"c1"}

        # 2. QueryExpr (comparison + logical AND + range IN)
        q_expr = eq("tenant", "acme") & gte("score", 5)
        q_res = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters=q_expr,
        )
        assert {c.chunk_id for c in q_res} == {"c1"}

        in_expr = in_list("tenant", ["beta"])
        in_res = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters=in_expr,
        )
        assert {c.chunk_id for c in in_res} == {"c3"}

        # 3. QueryExpr with where_document text match
        doc_expr = eq("tenant", "acme") & MatchExpr(field="content", value="photonics")
        doc_res = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters=doc_expr,
        )
        assert {c.chunk_id for c in doc_res} == {"c1"}

        # 4. Unsupported filter type fails closed instead of returning unfiltered chunks
        unsupported = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters=object(),
        )
        assert unsupported == []

    @pytest.mark.asyncio
    async def test_graph_backfill_milvus_combines_chunk_id_with_dict_and_query_expr(self):
        """Milvus backfill combines chunk_id predicate with dict and QueryExpr filters."""
        recorded_filters: List[str] = []

        def _fake_milvus_query(collection_name, filter, output_fields, limit):
            recorded_filters.append(filter)
            if 'tenant == "acme"' in filter and "score >= 5" in filter:
                return [{"content": "matched", "metadata": {"chunk_id": "c1", "tenant": "acme"}, "document_id": "d1"}]
            if 'tenant == "acme"' in filter and "score" not in filter:
                return [{"content": "matched", "metadata": {"chunk_id": "c1", "tenant": "acme"}, "document_id": "d1"}]
            return []

        milvus_client = MagicMock(spec=MilvusClient)
        milvus_client.query.side_effect = _fake_milvus_query

        chunk_store = MagicMock()
        chunk_store.client = milvus_client
        chunk_store.collection_name = "chunks"

        chunk_retriever = AsyncMock(spec=HybridRetriever)
        chunk_retriever.vector_store = chunk_store
        graph_retriever = GraphRetriever(
            chunk_retriever=chunk_retriever,
            triple_retriever=AsyncMock(spec=SparseRetriever),
        )
        triples = [RetrievalResult(text="t1", score=0.9, chunk_id="c1", metadata={"chunk_id": "c1"})]

        # Dict filter
        dict_chunks = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters={"tenant": "acme"},
        )
        assert len(dict_chunks) == 1
        assert recorded_filters[-1] == '(chunk_id == "c1") && (tenant == "acme")'

        # QueryExpr filter
        expr_chunks = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters=eq("tenant", "acme") & gte("score", 5),
        )
        assert len(expr_chunks) == 1
        assert 'chunk_id == "c1"' in recorded_filters[-1]
        assert 'tenant == "acme"' in recorded_filters[-1]
        assert "score >= 5" in recorded_filters[-1]

        # Non-matching QueryExpr returns empty
        miss_chunks = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters=eq("tenant", "other"),
        )
        assert miss_chunks == []

        # Unsupported filter fails closed without calling Milvus
        prev_calls = len(recorded_filters)
        bad_chunks = await graph_retriever._fetch_chunks(  # pylint: disable=protected-access
            triples,
            mode="hybrid",
            filters=object(),
        )
        assert bad_chunks == []
        assert len(recorded_filters) == prev_calls


@pytest.mark.asyncio
async def test_graph_knowledge_base_agentic_keeps_chunk_filters_off_triple_lookup():
    """agentic=True + use_graph=True with chunk-only metadata still expands across chunks."""
    chunk_rows = [
        {
            "id": "c_seed",
            "document": "Seed chunk for acme",
            "metadata": {"chunk_id": "c_seed", "doc_id": "d1", "tenant": "acme"},
        },
        {
            "id": "c_expanded_match",
            "document": "Expanded chunk for acme",
            "metadata": {"chunk_id": "c_expanded_match", "doc_id": "d2", "tenant": "acme"},
        },
        {
            "id": "c_expanded_foreign",
            "document": "Expanded chunk for other tenant",
            "metadata": {"chunk_id": "c_expanded_foreign", "doc_id": "d3", "tenant": "other"},
        },
    ]
    graph_retriever, _ = _make_chroma_graph_retriever(chunk_rows)

    seed_chunk = RetrievalResult(
        text="Seed chunk for acme",
        score=0.9,
        chunk_id="c_seed",
        doc_id="d1",
        metadata={"chunk_id": "c_seed", "doc_id": "d1", "tenant": "acme"},
    )
    chunk_retriever = graph_retriever.chunk_retriever
    chunk_retriever.retrieve = AsyncMock(return_value=[seed_chunk])

    expanded_match_triple = RetrievalResult(
        text="Acme builds Rockets",
        score=0.85,
        chunk_id="c_expanded_match",
        doc_id="d2",
        metadata={"chunk_id": "c_expanded_match", "doc_id": "d2", "triple": '["Acme", "builds", "Rockets"]'},
    )
    expanded_foreign_triple = RetrievalResult(
        text="Acme partnered_with OtherCorp",
        score=0.95,
        chunk_id="c_expanded_foreign",
        doc_id="d3",
        metadata={
            "chunk_id": "c_expanded_foreign",
            "doc_id": "d3",
            "triple": '["Acme", "partnered_with", "OtherCorp"]',
        },
    )

    async def _link_query(query, top_k=1, mode="hybrid", **kwargs):
        if kwargs.get("filters"):
            return []
        return [
            SearchResult(
                id="t_seed",
                text="Alice works_at Acme",
                score=0.9,
                metadata={"chunk_id": "c_seed", "doc_id": "d1", "triple": '["Alice", "works_at", "Acme"]'},
            )
        ]

    async def _triple_retrieve(query, top_k=10, mode="hybrid", **kwargs):
        if kwargs.get("filters"):
            return []
        return [expanded_match_triple, expanded_foreign_triple]

    embedder = AsyncMock()
    embedder.embed_documents = AsyncMock(side_effect=lambda texts, **_kw: [[1.0, 0.0] for _ in texts])
    triple_retriever = graph_retriever.triple_retriever
    triple_retriever.embed_model = embedder
    triple_retriever.retrieve = AsyncMock(side_effect=_triple_retrieve)
    triple_retriever.retrieve_search_results = AsyncMock(side_effect=_link_query)

    llm_client = AsyncMock()
    llm_client.invoke = AsyncMock(
        side_effect=[
            MagicMock(content='[["Alice", "works_at", "Acme"]]'),
            MagicMock(content='[["Acme", "builds", "Rockets"]]'),
            MagicMock(content='{"sufficient": true, "next_question": null}'),
        ]
    )
    kb = GraphKnowledgeBase(
        config=KnowledgeBaseConfig(kb_id="kb_agentic", index_type="hybrid", use_graph=True),
        llm_client=llm_client,
    )
    kb.graph_retriever = graph_retriever

    results = await kb.retrieve(
        "What does Acme build?",
        config=RetrievalConfig(
            use_graph=True,
            agentic=True,
            graph_expansion=True,
            top_k=5,
            filters={"tenant": "acme"},
        ),
    )

    # Chunk retrieval and backfill keep the chunk metadata filter.
    assert chunk_retriever.retrieve.await_args.kwargs["filters"] == {"tenant": "acme"}
    assert triple_retriever.retrieve_search_results.await_count >= 1
    for call in triple_retriever.retrieve_search_results.await_args_list:
        assert "filters" not in call.kwargs
    for call in triple_retriever.retrieve.await_args_list:
        assert "filters" not in call.kwargs

    returned_chunk_ids = {c.chunk_id for c in results}
    assert "c_seed" in returned_chunk_ids
    assert "c_expanded_match" in returned_chunk_ids
    assert "c_expanded_foreign" not in returned_chunk_ids
