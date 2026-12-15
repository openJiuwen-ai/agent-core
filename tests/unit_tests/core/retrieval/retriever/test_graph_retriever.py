# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""
Graph retriever test cases
"""

from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.retrieval import GraphRetriever, RetrievalResult
from openjiuwen.core.retrieval.common.triple_beam import TripleBeam
from openjiuwen.core.retrieval.retriever.graph_retriever import TripleBeamSearch
from openjiuwen.core.retrieval.retriever.hybrid_retriever import HybridRetriever


class _RetrieverStubNoIndexType:
    """Like HybridRetriever: has retrieve/embed_model; index_type optional (AsyncMock would fake index_type)."""

    def __init__(self, index_type: Optional[str] = None) -> None:
        self.embed_model = AsyncMock()
        self.retrieve = AsyncMock(return_value=[])
        if index_type is not None:
            self.index_type = index_type


def _chroma_where_matches(metadata: dict, where: dict) -> bool:
    """Mirror Chroma's ``where`` semantics: top-level $and/$or + per-field {$in,$eq,$gt,...}."""
    if "$and" in where:
        return all(_chroma_where_matches(metadata, clause) for clause in where["$and"])
    if "$or" in where:
        return any(_chroma_where_matches(metadata, clause) for clause in where["$or"])
    for key, expected in where.items():
        actual = metadata.get(key)
        if isinstance(expected, dict):
            for op, val in expected.items():
                if op == "$in":
                    if actual not in val:
                        return False
                elif op == "$eq":
                    if actual != val:
                        return False
                elif op == "$gt":
                    if not (actual is not None and actual > val):
                        return False
                else:
                    return False  # unsupported op -> conservative no-match
        elif actual != expected:
            return False
    return True


class _FakeChromaCollection:
    """Chroma collection whose get() applies a where clause; records every where seen."""

    def __init__(self, docs):
        self.docs = docs
        self.wheres = []

    @property
    def last_where(self):
        # Back-compat for single-chunk tests; ``_fetch_chunks`` fans chunks out
        # concurrently via ``asyncio.gather``, so multi-chunk assertions must read
        # ``wheres`` (a single "last" slot is racy there).
        return self.wheres[-1] if self.wheres else None

    def get(self, where=None, limit=None):
        self.wheres.append(where)
        out = []
        for d in self.docs:
            if where is not None and not _chroma_where_matches(d.get("metadata", {}), where):
                continue
            out.append(d)
            if limit is not None and len(out) >= limit:
                break
        return {
            "ids": [d["id"] for d in out],
            "documents": [d["content"] for d in out],
            "metadatas": [d["metadata"] for d in out],
        }


class _FakeChromaClient:
    """Mimics a chromadb client: get_collection + list_collections (for _is_chroma_client)."""

    def __init__(self, collection):
        self._collection = collection

    def get_collection(self, name=None):
        return self._collection

    def list_collections(self):
        return []


@pytest.fixture
def mock_chunk_retriever():
    """Create mock chunk retriever"""
    retriever = AsyncMock()
    retriever.retrieve = AsyncMock(
        return_value=[
            RetrievalResult(
                text="Chunk result 1",
                score=0.9,
                chunk_id="chunk_1",
                doc_id="doc_1",
                metadata={"chunk_id": "chunk_1", "doc_id": "doc_1"},
            ),
            RetrievalResult(
                text="Chunk result 2",
                score=0.8,
                chunk_id="chunk_2",
                doc_id="doc_1",
                metadata={"chunk_id": "chunk_2", "doc_id": "doc_1"},
            ),
        ]
    )
    return retriever


@pytest.fixture
def mock_triple_retriever():
    """Create mock triple retriever"""
    retriever = AsyncMock()
    retriever.retrieve = AsyncMock(
        return_value=[
            RetrievalResult(
                text="Triple result 1",
                score=0.85,
                metadata={"chunk_id": "chunk_3", "doc_id": "doc_1"},
            ),
        ]
    )
    return retriever


@pytest.fixture
def mock_vector_store():
    """Create mock vector store"""
    store = MagicMock()
    store.collection_name = None
    return store


@pytest.fixture
def mock_embed_model():
    """Create mock embedding model"""
    model = AsyncMock()
    model.embed_query = AsyncMock(return_value=[0.1] * 384)
    return model


class TestGraphRetriever:
    """Graph retriever tests"""

    @classmethod
    def test_init_with_retrievers(cls, mock_chunk_retriever, mock_triple_retriever):
        """Test initialization with retrievers"""
        retriever = GraphRetriever(
            chunk_retriever=mock_chunk_retriever,
            triple_retriever=mock_triple_retriever,
        )
        assert retriever.chunk_retriever == mock_chunk_retriever
        assert retriever.triple_retriever == mock_triple_retriever

    @classmethod
    def test_init_with_vector_store(cls, mock_vector_store, mock_embed_model):
        """Test initialization with vector store"""
        retriever = GraphRetriever(
            vector_store=mock_vector_store,
            embed_model=mock_embed_model,
            chunk_collection="chunks",
            triple_collection="triples",
        )
        assert retriever.vector_store == mock_vector_store
        assert retriever.embed_model == mock_embed_model
        assert retriever.chunk_collection == "chunks"
        assert retriever.triple_collection == "triples"

    @pytest.mark.asyncio
    async def test_retrieve_score_threshold_invalid_mode(self, mock_chunk_retriever):
        """Test using score threshold in non-vector mode"""
        retriever = GraphRetriever(chunk_retriever=mock_chunk_retriever)

        with pytest.raises(BaseError, match="score_threshold is only supported"):
            await retriever.retrieve("test query", top_k=5, mode="sparse", score_threshold=0.8)

    @pytest.mark.asyncio
    async def test_graph_expansion_empty_chunks(self, mock_chunk_retriever):
        """Test graph expansion (empty initial chunks)"""
        retriever = GraphRetriever(chunk_retriever=mock_chunk_retriever)

        results = await retriever.graph_expansion(
            query="test query",
            chunks=[],
            topk=5,
            mode="hybrid",
        )
        # Should return empty list or fallback results
        assert isinstance(results, list)

    @pytest.mark.asyncio
    async def test_close(self, mock_chunk_retriever, mock_triple_retriever):
        """Test closing retriever"""
        mock_chunk_retriever.close = AsyncMock()
        mock_triple_retriever.close = AsyncMock()

        retriever = GraphRetriever(
            chunk_retriever=mock_chunk_retriever,
            triple_retriever=mock_triple_retriever,
        )

        await retriever.close()
        mock_chunk_retriever.close.assert_called_once()
        mock_triple_retriever.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_sync_close(self, mock_chunk_retriever):
        """Test closing retriever (synchronous close method)"""
        mock_chunk_retriever.close = MagicMock()

        retriever = GraphRetriever(chunk_retriever=mock_chunk_retriever)

        await retriever.close()
        mock_chunk_retriever.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_no_close_method(self):
        """Test closing retriever without close method"""
        mock_retriever = MagicMock()
        del mock_retriever.close  # Remove close method

        retriever = GraphRetriever(chunk_retriever=mock_retriever)
        # Should not raise exception
        await retriever.close()


class TestTripleBeamSearch:
    """TripleBeamSearch tests - testing critical beam search functionality"""

    @pytest.fixture
    def mock_retriever_with_embed(self):
        """Create mock retriever with embed model"""
        retriever = AsyncMock()
        embed_model = AsyncMock()
        embed_model.max_batch_size = 32
        embed_model.embed_documents = AsyncMock()
        retriever.embed_model = embed_model
        retriever.retrieve = AsyncMock()
        return retriever

    @classmethod
    def test_init_invalid_max_length(cls, mock_retriever_with_embed):
        """Test TripleBeamSearch validation"""
        with pytest.raises(BaseError, match="expect max_length >= 1"):
            TripleBeamSearch(
                retriever=mock_retriever_with_embed,
                max_length=0,
            )

    @pytest.mark.asyncio
    async def test_beam_search_no_embed_model(self):
        """Test beam search fails gracefully without embed model"""
        retriever = AsyncMock()
        retriever.embed_model = None
        search = TripleBeamSearch(retriever=retriever)

        triples = [RetrievalResult(text="triple1", score=0.9)]

        with pytest.raises(BaseError, match="embed_model is required"):
            await search.beam_search("test query", triples)

    @pytest.mark.asyncio
    async def test_beam_search_basic(self, mock_retriever_with_embed):
        """Test beam search core algorithm"""
        # Setup mock embeddings - need to handle multiple calls
        # First call: initial embedding of triples + query
        # Second call: embedding of beam paths during expansion
        mock_retriever_with_embed.embed_model.embed_documents = AsyncMock(
            side_effect=[
                # First call: embed triples + query
                [
                    [0.1, 0.2, 0.3],  # triple1 embedding
                    [0.2, 0.3, 0.4],  # triple2 embedding
                    [0.15, 0.25, 0.35],  # query embedding
                ],
                # Second call: embed beam paths (2 beams without expansion)
                [
                    [0.1, 0.2, 0.3],  # beam1 path
                    [0.2, 0.3, 0.4],  # beam2 path
                ],
            ]
        )

        # Mock retrieve to return empty (no candidates for expansion)
        mock_retriever_with_embed.retrieve = AsyncMock(return_value=[])

        triples = [
            RetrievalResult(
                text="entity1 relation entity2",
                score=0.9,
                metadata={"triple": '["entity1", "relation", "entity2"]'},
            ),
            RetrievalResult(
                text="entity3 relation entity4",
                score=0.8,
                metadata={"triple": '["entity3", "relation", "entity4"]'},
            ),
        ]

        search = TripleBeamSearch(
            retriever=mock_retriever_with_embed,
            num_beams=2,
            max_length=2,
        )

        beams = await search.beam_search("test query", triples)

        assert len(beams) == 2
        assert all(isinstance(b, TripleBeam) for b in beams)
        # Since there are no candidates, beams remain at length 1 (no expansion happened)
        assert all(len(b) == 1 for b in beams)

    @pytest.mark.asyncio
    async def test_search_candidates_bm25_index_type_uses_sparse_mode(self, mock_retriever_with_embed):
        """Triple candidate search maps retriever index_type bm25 to retrieve(mode='sparse')."""
        mock_retriever_with_embed.index_type = "bm25"
        mock_retriever_with_embed.retrieve = AsyncMock(return_value=[])
        search = TripleBeamSearch(retriever=mock_retriever_with_embed, num_candidates_per_beam=50)
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="entity1 relation entity2",
                    score=0.9,
                    metadata={"triple": '["entity1", "relation", "entity2"]'},
                )
            ],
            0.9,
        )

        await search._search_candidates(beam)  # pylint: disable=protected-access

        mock_retriever_with_embed.retrieve.assert_called_once()
        _, kwargs = mock_retriever_with_embed.retrieve.call_args
        assert kwargs["mode"] == "sparse"
        assert kwargs["top_k"] == 50
        assert "entity1" in kwargs["query"] and "entity2" in kwargs["query"]

    @pytest.mark.asyncio
    async def test_search_candidates_non_bm25_index_type_passes_through(self, mock_retriever_with_embed):
        """Other index_type values are forwarded to retrieve unchanged."""
        mock_retriever_with_embed.index_type = "hybrid"
        mock_retriever_with_embed.retrieve = AsyncMock(return_value=[])
        search = TripleBeamSearch(retriever=mock_retriever_with_embed)
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="a rel b",
                    score=1.0,
                    metadata={"triple": '["a", "rel", "b"]'},
                )
            ],
            1.0,
        )

        await search._search_candidates(beam)  # pylint: disable=protected-access

        _, kwargs = mock_retriever_with_embed.retrieve.call_args
        assert kwargs["mode"] == "hybrid"

    @pytest.mark.asyncio
    async def test_search_candidates_uses_retrieve_mode_when_no_index_type(self):
        """When nested retriever has no index_type, retrieve_mode from GraphRetriever must be used."""
        stub = _RetrieverStubNoIndexType()
        assert not hasattr(stub, "index_type")
        search = TripleBeamSearch(
            retriever=stub,
            retrieve_mode="hybrid",
            num_candidates_per_beam=7,
        )
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="entity1 relation entity2",
                    score=0.9,
                    metadata={"triple": '["entity1", "relation", "entity2"]'},
                )
            ],
            0.9,
        )

        await search._search_candidates(beam)  # pylint: disable=protected-access

        stub.retrieve.assert_called_once()
        _, kwargs = stub.retrieve.call_args
        assert kwargs["mode"] == "hybrid"
        assert kwargs["top_k"] == 7

    @pytest.mark.asyncio
    async def test_search_candidates_retrieve_mode_vector_when_no_index_type(self):
        stub = _RetrieverStubNoIndexType()
        search = TripleBeamSearch(
            retriever=stub,
            retrieve_mode="vector",
            num_candidates_per_beam=3,
        )
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="x rel y",
                    score=1.0,
                    metadata={"triple": '["x", "rel", "y"]'},
                )
            ],
            1.0,
        )

        await search._search_candidates(beam)  # pylint: disable=protected-access

        assert stub.retrieve.call_args.kwargs["mode"] == "vector"

    @pytest.mark.asyncio
    async def test_search_candidates_defaults_hybrid_without_index_type_or_retrieve_mode(self):
        """Regression: getattr(..., None) + default hybrid avoids AttributeError on HybridRetriever."""
        stub = _RetrieverStubNoIndexType()
        search = TripleBeamSearch(retriever=stub, num_candidates_per_beam=5)
        assert search.retrieve_mode is None
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="a rel b",
                    score=1.0,
                    metadata={"triple": '["a", "rel", "b"]'},
                )
            ],
            1.0,
        )

        await search._search_candidates(beam)  # pylint: disable=protected-access

        assert stub.retrieve.call_args.kwargs["mode"] == "hybrid"

    @pytest.mark.asyncio
    async def test_search_candidates_retriever_index_type_overrides_retrieve_mode(self):
        """Explicit index_type on retriever wins over retrieve_mode."""
        stub = _RetrieverStubNoIndexType(index_type="vector")
        search = TripleBeamSearch(
            retriever=stub,
            retrieve_mode="hybrid",
            num_candidates_per_beam=2,
        )
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="p rel q",
                    score=1.0,
                    metadata={"triple": '["p", "rel", "q"]'},
                )
            ],
            1.0,
        )

        await search._search_candidates(beam)  # pylint: disable=protected-access

        assert stub.retrieve.call_args.kwargs["mode"] == "vector"

    @pytest.mark.asyncio
    async def test_search_candidates_real_hybrid_retriever_no_index_type_uses_retrieve_mode(self):
        """Production HybridRetriever has no index_type until injected; retrieve_mode must suffice."""
        vs = MagicMock()
        emb = AsyncMock()
        hr = HybridRetriever(vector_store=vs, embed_model=emb)
        assert getattr(hr, "index_type", None) is None
        hr.retrieve = AsyncMock(return_value=[])
        search = TripleBeamSearch(retriever=hr, retrieve_mode="hybrid", num_candidates_per_beam=11)
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="u rel v",
                    score=1.0,
                    metadata={"triple": '["u", "rel", "v"]'},
                )
            ],
            1.0,
        )

        await search._search_candidates(beam)  # pylint: disable=protected-access

        hr.retrieve.assert_called_once()
        assert hr.retrieve.call_args.kwargs["mode"] == "hybrid"


class TestGraphRetrieverDynamicRetrieverIndexType:
    """get_retriever_for_mode copies GraphRetriever.index_type onto dynamically built retrievers."""

    @staticmethod
    def test_injects_index_type_hybrid_onto_hybrid_triple_retriever(mock_vector_store, mock_embed_model):
        gr = GraphRetriever(
            vector_store=mock_vector_store,
            embed_model=mock_embed_model,
            chunk_collection="kb_x_chunks",
            triple_collection="kb_x_triples",
        )
        gr.index_type = "hybrid"
        triple_r = gr.get_retriever_for_mode("hybrid", is_chunk=False)
        assert triple_r.index_type == "hybrid"

    @staticmethod
    def test_injects_index_type_onto_vector_retriever(mock_vector_store, mock_embed_model):
        gr = GraphRetriever(
            vector_store=mock_vector_store,
            embed_model=mock_embed_model,
            chunk_collection="kb_x_chunks",
            triple_collection="kb_x_triples",
        )
        gr.index_type = "vector"
        r = gr.get_retriever_for_mode("vector", is_chunk=True)
        assert r.index_type == "vector"

    @staticmethod
    def test_skips_injection_when_graph_index_type_unset(mock_vector_store, mock_embed_model):
        gr = GraphRetriever(
            vector_store=mock_vector_store,
            embed_model=mock_embed_model,
            chunk_collection="kb_x_chunks",
            triple_collection="kb_x_triples",
        )
        assert gr.index_type is None
        triple_r = gr.get_retriever_for_mode("hybrid", is_chunk=False)
        assert not hasattr(triple_r, "index_type")


class TestGraphRetrieverFilters:
    """issue #2431: graph 路径也不能丢 filters

    GraphKnowledgeBase 一直把 retrieval_config.filters 传给 GraphRetriever.retrieve()，
    但 GraphRetriever 没有该形参，filters 落进 **kwargs 后再也没有被读出，于是
    use_graph=True 时过滤条件被静默绕过，会返回不属于请求范围的 chunk。

    filters 的作用范围只到 chunk 集合：triples 集合只有 doc_id / chunk_id / triple /
    chunk_index，把 chunk 级键（如 tenant）压到 triples 检索上匹配不到任何候选，
    会让图扩展静默退化成纯 chunk 检索，因此那里不传，改在回填 chunk 时过滤。
    """

    @pytest.fixture
    def chunk_retriever(self):
        # 用文件顶部的 stub：裸 AsyncMock 会被 getattr 当成有 SUPPORTED_MODES
        return _RetrieverStubNoIndexType()

    @pytest.mark.asyncio
    async def test_retrieve_forwards_filters_to_chunk_retrieval(self, chunk_retriever):
        retriever = GraphRetriever(chunk_retriever=chunk_retriever)

        await retriever.retrieve("query", top_k=5, mode="hybrid", filters={"tenant": "a"})

        assert chunk_retriever.retrieve.await_args.kwargs["filters"] == {"tenant": "a"}

    @pytest.mark.asyncio
    async def test_empty_result_sparse_fallback_keeps_filters(self):
        """初始 chunk 为空时的 sparse 兜底同样不能丢过滤条件"""
        sparse_retriever = AsyncMock()
        sparse_retriever.retrieve = AsyncMock(return_value=[])
        retriever = GraphRetriever()
        retriever.get_retriever_for_mode = MagicMock(return_value=sparse_retriever)

        await retriever.graph_expansion(
            query="query",
            chunks=[],
            topk=5,
            mode="sparse",
            filters={"tenant": "a"},
        )

        assert sparse_retriever.retrieve.await_args.kwargs["filters"] == {"tenant": "a"}

    @pytest.mark.asyncio
    async def test_beam_search_does_not_push_chunk_filters_to_triple_search(self):
        """triples 集合没有 chunk 元数据字段，chunk 级 filters 传下去会让扩展候选恒为空"""
        chunk_retriever = _RetrieverStubNoIndexType()
        chunk_retriever.retrieve = AsyncMock(
            return_value=[
                RetrievalResult(
                    text="a b c",
                    score=0.9,
                    chunk_id="chunk_1",
                    metadata={"chunk_id": "chunk_1", "triple": '["a", "b", "c"]'},
                )
            ]
        )
        triple_retriever = _RetrieverStubNoIndexType()
        embed_model = AsyncMock()
        embed_model.max_batch_size = 32
        embed_model.embed_documents = AsyncMock(return_value=[[0.1, 0.2, 0.3]] * 2)
        triple_retriever.embed_model = embed_model

        retriever = GraphRetriever(chunk_retriever=chunk_retriever, triple_retriever=triple_retriever)
        retriever._fetch_triples = AsyncMock(return_value=chunk_retriever.retrieve.return_value)

        await retriever.retrieve("query", top_k=5, mode="hybrid", filters={"tenant": "a"})

        assert "filters" not in triple_retriever.retrieve.await_args.kwargs

    @pytest.mark.asyncio
    async def test_search_candidates_does_not_forward_chunk_filters(self):
        triple_retriever = AsyncMock()
        triple_retriever.retrieve = AsyncMock(return_value=[])

        search = TripleBeamSearch(retriever=triple_retriever)
        beam = TripleBeam(
            [
                RetrievalResult(
                    text="a b c",
                    score=0.9,
                    metadata={"triple": '["a", "b", "c"]'},
                )
            ],
            0.9,
        )

        await search._search_candidates(beam)

        assert "filters" not in triple_retriever.retrieve.await_args.kwargs

    @pytest.mark.parametrize(
        "filters, expected",
        [
            ({"tenant": "a"}, True),
            ({"tenant": "b"}, False),
            ({"tenant": ["a", "c"]}, True),
            ({"tenant": ["b", "c"]}, False),
            ({}, True),
        ],
    )
    def test_chunk_in_filter_scope(self, filters, expected):
        chunk = RetrievalResult(
            text="in scope",
            score=0.5,
            chunk_id="chunk_a",
            doc_id="doc_a",
            metadata={"chunk_id": "chunk_a", "tenant": "a"},
        )

        assert GraphRetriever._chunk_in_filter_scope(chunk, filters) is expected

    @pytest.mark.parametrize(
        "filters",
        [
            {"$and": [{"tenant": "a"}, {"lang": "en"}]},
            {"$or": [{"tenant": "a"}, {"tenant": "b"}]},
            {"tenant": {"$in": ["a", "b"]}},
        ],
    )
    def test_chunk_in_filter_scope_skips_operator_dicts(self, filters):
        """操作符 dict 不是元数据键：本地不判（交给 store），否则 $and 会被当键名整体误杀"""
        chunk = RetrievalResult(
            text="in scope",
            score=0.5,
            chunk_id="chunk_a",
            doc_id="doc_a",
            metadata={"chunk_id": "chunk_a", "tenant": "a", "lang": "en"},
        )

        # 本地快速路径对操作符 dict 一律放行（True），不把它当元数据键去比对
        assert GraphRetriever._chunk_in_filter_scope(chunk, filters) is True

    @pytest.mark.asyncio
    async def test_fetch_chunks_pushes_queryexpr_filter_to_chroma(self):
        """QueryExpr 过滤必须下推到 Chroma 查询，而不是本地猜：否则回填越过过滤范围"""
        from openjiuwen.core.foundation.store.query import eq

        collection = _FakeChromaCollection(
            [
                {"id": "c1", "content": "in", "metadata": {"chunk_id": "c1", "tenant": "a"}},
                {"id": "c2", "content": "out", "metadata": {"chunk_id": "c2", "tenant": "b"}},
            ]
        )
        client = _FakeChromaClient(collection)
        chunk_retriever = MagicMock()
        chunk_retriever.SUPPORTED_MODES = {"vector", "sparse", "hybrid"}
        chunk_retriever.vector_store = MagicMock()
        chunk_retriever.vector_store.client = client
        chunk_retriever.vector_store.collection_name = "chunks"

        retriever = GraphRetriever(chunk_retriever=chunk_retriever)
        triples = [
            RetrievalResult(text="t", score=0.9, chunk_id="c1", metadata={"chunk_id": "c1"}),
            RetrievalResult(text="t", score=0.8, chunk_id="c2", metadata={"chunk_id": "c2"}),
        ]

        chunks = await retriever._fetch_chunks(triples, mode="hybrid", filters=eq("tenant", "a"))

        assert [c.chunk_id for c in chunks] == ["c1"]
        # 下推的 where 里带了 tenant 条件，而不是只按 chunk_id 查
        last_where = collection.last_where
        assert last_where is not None
        assert "tenant" in str(last_where)

    @pytest.mark.asyncio
    async def test_fetch_chunks_pushes_operator_dict_filter_to_chroma(self):
        """操作符 dict（$and/$in）同样下推给 Chroma，本地不再误杀在范围内的 chunk"""
        collection = _FakeChromaCollection(
            [
                {"id": "c1", "content": "in", "metadata": {"chunk_id": "c1", "tenant": "a", "lang": "en"}},
                {"id": "c2", "content": "out", "metadata": {"chunk_id": "c2", "tenant": "b", "lang": "en"}},
            ]
        )
        client = _FakeChromaClient(collection)
        chunk_retriever = MagicMock()
        chunk_retriever.SUPPORTED_MODES = {"vector", "sparse", "hybrid"}
        chunk_retriever.vector_store = MagicMock()
        chunk_retriever.vector_store.client = client
        chunk_retriever.vector_store.collection_name = "chunks"

        retriever = GraphRetriever(chunk_retriever=chunk_retriever)
        triples = [
            RetrievalResult(text="t", score=0.9, chunk_id="c1", metadata={"chunk_id": "c1"}),
            RetrievalResult(text="t", score=0.8, chunk_id="c2", metadata={"chunk_id": "c2"}),
        ]

        chunks = await retriever._fetch_chunks(
            triples, mode="hybrid", filters={"$and": [{"tenant": "a"}, {"lang": "en"}]}
        )

        assert [c.chunk_id for c in chunks] == ["c1"]

    @pytest.mark.parametrize(
        "filters, expected_substring",
        [
            ({"tenant": "a"}, 'tenant == "a"'),
            ({"tenant": "a", "lang": "en"}, 'lang == "en"'),
        ],
    )
    def test_milvus_filter_for_filters_pushes_flat_dict(self, filters, expected_substring):
        """Milvus 下推：平铺 dict 归一成布尔表达式，与 milvus_store 同一套拼接"""
        from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever

        expr = GraphRetriever._milvus_filter_for_filters(filters)
        assert expected_substring in expr

    def test_milvus_filter_for_filters_pushes_queryexpr(self):
        from openjiuwen.core.foundation.store.query import eq
        from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever

        expr = GraphRetriever._milvus_filter_for_filters(eq("tenant", "a"))
        assert "tenant == " in expr and '"a"' in expr

    def test_milvus_filter_for_filters_skips_operator_dict(self):
        """操作符 dict 在 Milvus 布尔表达式里无法表达，跳过（不本地猜）"""
        from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever

        assert GraphRetriever._milvus_filter_for_filters({"$and": [{"tenant": "a"}]}) == ""

    def test_milvus_filter_for_filters_renders_sequence_as_in(self):
        """序列值是成员过滤，不是等值：拼成 `key in [...]`，不能拼出非法的 `key == ['a','b']`"""
        from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever

        expr = GraphRetriever._milvus_filter_for_filters({"tenant": ["a", "b"]})
        assert expr == 'tenant in ["a", "b"]'

    def test_milvus_filter_for_filters_renders_none_as_is_null(self):
        """`key == None` 不是合法的 Milvus 表达式；None 必须走 `is null`"""
        from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever

        assert GraphRetriever._milvus_filter_for_filters({"tenant": None}) == "tenant is null"

    def test_milvus_filter_for_filters_mixed_values(self):
        """混合形态：序列走 in、字符串走等号、数值原样；用 && 连接"""
        from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever

        expr = GraphRetriever._milvus_filter_for_filters({"tenant": ["a", "b"], "lang": "en", "n": 3})
        assert expr == 'tenant in ["a", "b"] && lang == "en" && n == 3'

    def test_chroma_where_for_filters_renders_sequence_as_in(self):
        """Chroma 的 where 没有裸列表等值形式：序列值归一成 {"$in": [...]}"""
        from openjiuwen.core.retrieval.retriever.graph_retriever import GraphRetriever

        where = GraphRetriever._chroma_where_for_filters({"tenant": ["a", "b"], "lang": "en"})
        assert where == {"$and": [{"tenant": {"$in": ["a", "b"]}}, {"lang": "en"}]}

    @pytest.mark.asyncio
    async def test_fetch_chunks_milvus_merges_top_level_scalars_into_metadata(self):
        """Milvus query(output_fields=["*"]) 把 schema 标量列放在 item 顶层；本地复检必须能看到它们，
        否则已通过 store 过滤的在范围内 chunk 会被兜底复检全部误杀（bot 检视指出的静默回填为空）"""
        from pymilvus import MilvusClient

        class _FakeMilvusClient(MilvusClient):
            def __init__(self):
                self.last_filter = None

            def query(self, collection_name, filter=None, output_fields=None, limit=None):
                self.last_filter = filter
                # Top-level scalar column "tenant" (not inside nested metadata), like a real
                # Milvus schema column.
                return [{"id": 1, "content": "in scope", "score": 0.9, "tenant": "a", "metadata": {"chunk_id": "c1"}}]

        client = _FakeMilvusClient()
        chunk_retriever = MagicMock()
        chunk_retriever.SUPPORTED_MODES = {"vector", "sparse", "hybrid"}
        chunk_retriever.vector_store = MagicMock()
        chunk_retriever.vector_store.client = client
        chunk_retriever.vector_store.collection_name = "chunks"

        retriever = GraphRetriever(chunk_retriever=chunk_retriever)
        triples = [RetrievalResult(text="t", score=0.9, chunk_id="c1", metadata={"chunk_id": "c1"})]

        chunks = await retriever._fetch_chunks(triples, mode="hybrid", filters={"tenant": "a"})

        # Chunk survived the local re-check because tenant was merged from the top level.
        assert [c.chunk_id for c in chunks] == ["c1"]
        assert chunks[0].metadata["tenant"] == "a"
        # The pushed store filter carried the tenant condition too.
        assert 'tenant == "a"' in client.last_filter

    @pytest.mark.asyncio
    async def test_fetch_chunks_chroma_sequence_filter_pushed_as_in(self):
        """序列 filter 下推到 Chroma 时归一成 {"$in": [...]}，而不是裸列表（裸列表是非法 where）"""
        collection = _FakeChromaCollection(
            [
                {"id": "c1", "content": "in", "metadata": {"chunk_id": "c1", "tenant": "a"}},
                {"id": "c2", "content": "out", "metadata": {"chunk_id": "c2", "tenant": "b"}},
            ]
        )
        client = _FakeChromaClient(collection)
        chunk_retriever = MagicMock()
        chunk_retriever.SUPPORTED_MODES = {"vector", "sparse", "hybrid"}
        chunk_retriever.vector_store = MagicMock()
        chunk_retriever.vector_store.client = client
        chunk_retriever.vector_store.collection_name = "chunks"

        retriever = GraphRetriever(chunk_retriever=chunk_retriever)
        triples = [
            RetrievalResult(text="t", score=0.9, chunk_id="c1", metadata={"chunk_id": "c1"}),
            RetrievalResult(text="t", score=0.8, chunk_id="c2", metadata={"chunk_id": "c2"}),
        ]

        chunks = await retriever._fetch_chunks(triples, mode="hybrid", filters={"tenant": ["a", "c"]})

        # The $in clause made it into the pushed where; c2 (tenant "b") is filtered out by
        # the fake collection, c1 survives. Both chunks are fetched concurrently, so
        # assert on the full set of pushed clauses (order-independent), not "the last one".
        expected_wheres = {
            frozenset([("chunk_id", "c1")]),
            frozenset([("chunk_id", "c2")]),
        }
        assert len(collection.wheres) == 2
        seen_chunk_ids = set()
        for where in collection.wheres:
            assert "$and" in where and len(where["$and"]) == 2
            clause_a, clause_b = where["$and"]
            assert clause_b == {"tenant": {"$in": ["a", "c"]}}
            seen_chunk_ids.add(frozenset(clause_a.items()))
        assert seen_chunk_ids == expected_wheres
        assert [c.chunk_id for c in chunks] == ["c1"]

    @pytest.mark.asyncio
    async def test_graph_expansion_passes_filters_to_chunk_backfill(self):
        """beam 扩展回填 chunk 时仍要带上过滤条件，否则结果可能跑出请求范围"""
        retriever = GraphRetriever()
        retriever.get_retriever_for_mode = MagicMock(return_value=AsyncMock())
        retriever._fetch_triples = AsyncMock(
            return_value=[
                RetrievalResult(
                    text="a b c",
                    score=0.9,
                    chunk_id="chunk_1",
                    metadata={"chunk_id": "chunk_1", "triple": '["a", "b", "c"]'},
                )
            ]
        )
        retriever._fetch_chunks = AsyncMock(return_value=[])

        class _StubBeamSearch:
            def __init__(self, **kwargs) -> None:
                pass

            async def beam_search(self, query, triples):
                return [TripleBeam([triples[0]], 0.9)]

        with patch(
            "openjiuwen.core.retrieval.retriever.graph_retriever.TripleBeamSearch",
            _StubBeamSearch,
        ):
            await retriever.graph_expansion(
                query="query",
                chunks=[RetrievalResult(text="x", score=0.5, chunk_id="chunk_9", metadata={})],
                topk=5,
                mode="hybrid",
                filters={"tenant": "a"},
            )

        assert retriever._fetch_chunks.await_args.kwargs["filters"] == {"tenant": "a"}

    @pytest.mark.asyncio
    async def test_retrieve_without_filters_keeps_none(self, chunk_retriever):
        retriever = GraphRetriever(chunk_retriever=chunk_retriever)

        await retriever.retrieve("query", top_k=5, mode="hybrid")

        assert chunk_retriever.retrieve.await_args.kwargs["filters"] is None
