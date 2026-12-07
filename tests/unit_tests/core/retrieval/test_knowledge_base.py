# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""
Knowledge base abstract base class test cases
"""

from unittest.mock import AsyncMock, MagicMock

import asyncio

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.retrieval.knowledge_base import KnowledgeBase
from openjiuwen.core.retrieval.common.config import KnowledgeBaseConfig

KNOWLEDGE_BASE_ATTRIBUTES = [
    "database_name",
    "distance_metric",
    "index_type",
    "text_field",
    "vector_field",
    "sparse_vector_field",
    "metadata_field",
    "doc_id_field",
]


class ConcreteKnowledgeBase(KnowledgeBase):
    """Concrete knowledge base implementation for testing abstract base class"""

    async def parse_files(self, file_paths, **kwargs):
        return []

    async def add_documents(self, documents, **kwargs):
        return [doc.id_ for doc in documents]

    async def retrieve(self, query, config=None, **kwargs):
        return []

    async def delete_documents(self, doc_ids, **kwargs):
        return True

    async def update_documents(self, documents, **kwargs):
        return [doc.id_ for doc in documents]

    async def get_statistics(self):
        return {"kb_id": self.config.kb_id}


class TestKnowledgeBase:
    """Knowledge base abstract base class tests"""

    @staticmethod
    def test_init():
        """Test initialization"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        kb = ConcreteKnowledgeBase(config=config)
        assert kb.config == config
        assert kb.vector_store is None
        assert kb.embed_model is None
        assert kb.parser is None
        assert kb.chunker is None
        assert kb.extractor is None
        assert kb.index_manager is None
        assert kb.llm_client is None

    @staticmethod
    def test_init_with_components():
        """Test initialization with components"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        mock_vector_store = MagicMock()
        mock_embed_model = MagicMock()
        mock_parser = MagicMock()
        mock_chunker = MagicMock()
        mock_extractor = MagicMock()
        mock_index_manager = MagicMock()
        mock_llm_client = MagicMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_vector_store, attr, "test_value")
            setattr(mock_index_manager, attr, "test_value")

        kb = ConcreteKnowledgeBase(
            config=config,
            vector_store=mock_vector_store,
            embed_model=mock_embed_model,
            parser=mock_parser,
            chunker=mock_chunker,
            extractor=mock_extractor,
            index_manager=mock_index_manager,
            llm_client=mock_llm_client,
        )
        assert kb.vector_store == mock_vector_store
        assert kb.embed_model == mock_embed_model
        assert kb.parser == mock_parser
        assert kb.chunker == mock_chunker
        assert kb.extractor == mock_extractor
        assert kb.index_manager == mock_index_manager
        assert kb.llm_client == mock_llm_client

    @staticmethod
    def test_init_with_mismatch_metrics():
        """Test initialization with mismatching distance metric"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        mock_vector_store = MagicMock()
        mock_embed_model = MagicMock()
        mock_parser = MagicMock()
        mock_chunker = MagicMock()
        mock_extractor = MagicMock()
        mock_index_manager = MagicMock()
        mock_llm_client = MagicMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_vector_store, attr, "test_value")
            setattr(mock_index_manager, attr, "test_value")
        mock_vector_store.distance_metric = "some_metric"
        mock_index_manager.distance_metric = "different_metric"

        with pytest.raises(BaseError, match="incompatible distance_metric configs"):
            kb = ConcreteKnowledgeBase(
                config=config,
                vector_store=mock_vector_store,
                embed_model=mock_embed_model,
                parser=mock_parser,
                chunker=mock_chunker,
                extractor=mock_extractor,
                index_manager=mock_index_manager,
                llm_client=mock_llm_client,
            )
            del kb

    @staticmethod
    def test_init_with_mismatch_names():
        """Test initialization with mismatching database names"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        mock_vector_store = MagicMock()
        mock_embed_model = MagicMock()
        mock_parser = MagicMock()
        mock_chunker = MagicMock()
        mock_extractor = MagicMock()
        mock_index_manager = MagicMock()
        mock_llm_client = MagicMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_vector_store, attr, "test_value")
            setattr(mock_index_manager, attr, "test_value")
        mock_vector_store.database_name = "database_name"
        mock_index_manager.database_name = "different_name"

        with pytest.raises(BaseError, match="incompatible database_name configs"):
            kb = ConcreteKnowledgeBase(
                config=config,
                vector_store=mock_vector_store,
                embed_model=mock_embed_model,
                parser=mock_parser,
                chunker=mock_chunker,
                extractor=mock_extractor,
                index_manager=mock_index_manager,
                llm_client=mock_llm_client,
            )
            del kb

    @pytest.mark.asyncio
    async def test_close_with_async_close(self):
        """Test close (async close method)"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        mock_vector_store = AsyncMock()
        mock_vector_store.close = AsyncMock()
        mock_index_manager = AsyncMock()
        mock_index_manager.close = AsyncMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_vector_store, attr, "test_value")
            setattr(mock_index_manager, attr, "test_value")

        kb = ConcreteKnowledgeBase(
            config=config,
            vector_store=mock_vector_store,
            index_manager=mock_index_manager,
        )
        await kb.close()
        mock_vector_store.close.assert_called_once()
        mock_index_manager.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_with_sync_close(self):
        """Test close (sync close method)"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        mock_vector_store = MagicMock()
        mock_vector_store.close = MagicMock()
        mock_index_manager = MagicMock()
        mock_index_manager.close = MagicMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_vector_store, attr, "test_value")
            setattr(mock_index_manager, attr, "test_value")

        kb = ConcreteKnowledgeBase(
            config=config,
            vector_store=mock_vector_store,
            index_manager=mock_index_manager,
        )
        await kb.close()
        mock_vector_store.close.assert_called_once()
        mock_index_manager.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_with_none_components(self):
        """Test close (components are None)"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        kb = ConcreteKnowledgeBase(config=config)
        # Should not raise exception
        await kb.close()

    @pytest.mark.asyncio
    async def test_close_with_exception(self):
        """Test exception when closing"""
        config = KnowledgeBaseConfig(kb_id="test_kb")
        mock_vector_store = MagicMock()
        mock_vector_store.close = MagicMock(side_effect=Exception("Close error"))

        kb = ConcreteKnowledgeBase(
            config=config,
            vector_store=mock_vector_store,
        )
        # Should catch exception, not raise
        await kb.close()

    @pytest.mark.asyncio
    async def test_close_async_failure_still_closes_remaining_components(self):
        """A failing async close on one component must not leak the others.

        Before the fix, only the synchronous branch had try/except: an
        await obj.close() that raised propagated immediately and
        index_manager was never closed (and the caller got an exception
        out of close()).
        """
        config = KnowledgeBaseConfig(kb_id="test_kb")
        mock_vector_store = AsyncMock()
        mock_vector_store.close = AsyncMock(side_effect=RuntimeError("backend down"))
        mock_index_manager = AsyncMock()
        mock_index_manager.close = AsyncMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_vector_store, attr, "test_value")
            setattr(mock_index_manager, attr, "test_value")

        kb = ConcreteKnowledgeBase(
            config=config,
            vector_store=mock_vector_store,
            index_manager=mock_index_manager,
        )
        # Must not raise, and the second component must still be closed.
        await kb.close()
        mock_index_manager.close.assert_called_once()
        mock_vector_store.close.assert_called_once()


class _RaisingAsyncCloseStore:
    """Real async-close component whose close() raises (drives the async branch).

    AsyncMock was reported risky here (inspect.iscoroutinefunction historically
    returned False for it on some Python versions, silently flipping the test
    onto the sync branch); a hand-written coroutine function leaves no ambiguity.
    """

    def __init__(self):
        self.close_calls = 0
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(self, attr, "test_value")

    def check_vector_field(self):
        return None

    async def close(self):
        self.close_calls += 1
        raise RuntimeError("backend down")


class TestKnowledgeBaseCloseAsyncBranch:
    @pytest.mark.asyncio
    async def test_real_async_raising_close_still_closes_remaining_components(self):
        """A real async close() raising must not leak the remaining components.

        Mutation-tested guarantee: removing the try/except from the async
        branch (await obj.close()) makes this test fail, so the regression
        protection is real.
        """
        config = KnowledgeBaseConfig(kb_id="test_kb")
        store = _RaisingAsyncCloseStore()
        mock_index_manager = AsyncMock()
        mock_index_manager.close = AsyncMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_index_manager, attr, "test_value")

        kb = ConcreteKnowledgeBase(
            config=config,
            vector_store=store,
            index_manager=mock_index_manager,
        )
        # Must not raise, and the second component must still be closed.
        await kb.close()
        assert store.close_calls == 1, "the real async close must have been awaited"
        mock_index_manager.close.assert_called_once()


class _CancellableAsyncStore:
    """Async component that gets cancelled when its close() is awaited.

    Drives the CancelledError path: CancelledError derives from
    BaseException and bypasses `except Exception`, so without the
    cancellation-safe flow it would skip the remaining components.
    """

    def __init__(self):
        self.close_calls = 0
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(self, attr, "test_value")

    def check_vector_field(self):
        return None

    async def close(self):
        self.close_calls += 1
        await asyncio.sleep(30)  # the outer task cancellation lands here


class TestKnowledgeBaseCloseCancellation:
    @pytest.mark.asyncio
    async def test_cancellation_mid_close_still_closes_remaining_components(self):
        """A task cancelled inside vector_store.close must not leak index_manager.

        The CancelledError bypasses `except Exception`; the close flow must
        attempt every component first and only then re-raise the
        cancellation (never swallow it).
        """
        config = KnowledgeBaseConfig(kb_id="test_kb")
        store = _CancellableAsyncStore()
        mock_index_manager = AsyncMock()
        mock_index_manager.close = AsyncMock()
        for attr in KNOWLEDGE_BASE_ATTRIBUTES:
            setattr(mock_index_manager, attr, "test_value")

        kb = ConcreteKnowledgeBase(
            config=config,
            vector_store=store,
            index_manager=mock_index_manager,
        )

        task = asyncio.create_task(kb.close())
        await asyncio.sleep(0.05)  # let it reach the vector_store close await
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert store.close_calls == 1, "the cancelled close was entered exactly once"
        assert mock_index_manager.close.call_count == 1, (
            "cancellation during vector_store.close must not skip index_manager"
        )
