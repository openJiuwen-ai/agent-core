# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""
Regression tests: Indexer.build_index must keep the database_name given at construction.

build_index previously fell back to ``database_name=""`` when the kwarg was not
passed, so an indexer constructed with ``VectorStoreConfig(database_name="x")``
wrote data into the default database while delete_index still targeted "x",
which made the index impossible to delete.
"""

import importlib
import importlib.util
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.retrieval.common.config import IndexConfig, VectorStoreConfig
from openjiuwen.core.retrieval.common.document import TextChunk
from openjiuwen.core.retrieval.indexing.indexer.milvus_indexer import MilvusIndexer

MILVUS_INDEXER_MODULE = "openjiuwen.core.retrieval.indexing.indexer.milvus_indexer"
CHROMA_INDEXER_MODULE = "openjiuwen.core.retrieval.indexing.indexer.chroma_indexer"


def _get_chroma_indexer_module():
    """Import chroma_indexer, installing a minimal chromadb stub if chromadb is absent.

    The stub only provides the names referenced at import time (annotations and
    ``from chromadb.config import ...``); all chroma interactions are patched in
    the tests, so no real chromadb behaviour is exercised.
    """
    if "chromadb" not in sys.modules:
        try:
            chromadb_available = importlib.util.find_spec("chromadb") is not None
        except ValueError:
            chromadb_available = False
        if not chromadb_available:
            config_mod = types.ModuleType("chromadb.config")
            config_mod.DEFAULT_DATABASE = "default_database"
            config_mod.Settings = MagicMock(name="Settings")
            chromadb_mod = types.ModuleType("chromadb")
            chromadb_mod.PersistentClient = MagicMock(name="PersistentClient")
            chromadb_mod.AdminClient = MagicMock(name="AdminClient")
            chromadb_mod.Collection = object
            chromadb_mod.config = config_mod
            chromadb_mod.Settings = config_mod.Settings
            sys.modules["chromadb"] = chromadb_mod
            sys.modules["chromadb.config"] = config_mod

    return importlib.import_module(CHROMA_INDEXER_MODULE)


class _RecordingChromaStore:
    """Fake ChromaVectorStore recording the config used at construction time."""

    created_configs = []

    def __init__(self, config=None, **kwargs):
        self.config = config
        self.kwargs = kwargs
        self.collection = MagicMock(get=MagicMock(return_value={"ids": []}))
        _RecordingChromaStore.created_configs.append(config)

    @classmethod
    def create_client(cls, **kwargs):
        return MagicMock()

    async def add(self, data=None):
        return True


class _RecordingMilvusStore:
    """Fake MilvusVectorStore recording the config used at construction time."""

    created_configs = []

    def __init__(self, config=None, **kwargs):
        self.config = config
        self.kwargs = kwargs
        _RecordingMilvusStore.created_configs.append(config)

    @classmethod
    def create_client(cls, **kwargs):
        client = MagicMock()
        client.has_collection.return_value = True
        client.query.return_value = []
        return client

    async def add(self, data=None):
        return True


@pytest.fixture(autouse=True)
def _reset_recorders():
    _RecordingChromaStore.created_configs = []
    _RecordingMilvusStore.created_configs = []
    yield
    _RecordingChromaStore.created_configs = []
    _RecordingMilvusStore.created_configs = []


def _make_chunks():
    return [TextChunk(id_="1", text="chunk 1", doc_id="doc_1")]


class TestChromaIndexerDatabaseName:
    """ChromaIndexer.build_index must honor the constructor database_name."""

    @pytest.mark.asyncio
    async def test_build_index_uses_constructor_database_name(self):
        chroma_indexer_mod = _get_chroma_indexer_module()
        ChromaIndexer = chroma_indexer_mod.ChromaIndexer

        with patch(f"{CHROMA_INDEXER_MODULE}.ChromaVectorStore", _RecordingChromaStore):
            config = VectorStoreConfig(
                store_provider="chroma", collection_name="test_collection", database_name="research"
            )
            indexer = ChromaIndexer(config=config, chroma_path="/tmp/test_chroma")
            index_config = IndexConfig(index_name="test_index", index_type="bm25")

            result = await indexer.build_index(_make_chunks(), index_config)

        assert result is True
        assert len(_RecordingChromaStore.created_configs) == 1
        assert _RecordingChromaStore.created_configs[0].database_name == "research"


class TestMilvusIndexerDatabaseName:
    """MilvusIndexer.build_index must honor the constructor database_name."""

    @pytest.mark.asyncio
    async def test_build_index_uses_constructor_database_name(self):
        with patch(f"{MILVUS_INDEXER_MODULE}.MilvusVectorStore", _RecordingMilvusStore):
            config = VectorStoreConfig(
                store_provider="milvus", collection_name="test_collection", database_name="research"
            )
            indexer = MilvusIndexer(config=config, milvus_uri="http://localhost:19530")
            index_config = IndexConfig(index_name="test_index", index_type="bm25")

            result = await indexer.build_index(_make_chunks(), index_config)

        assert result is True
        assert len(_RecordingMilvusStore.created_configs) == 1
        assert _RecordingMilvusStore.created_configs[0].database_name == "research"
