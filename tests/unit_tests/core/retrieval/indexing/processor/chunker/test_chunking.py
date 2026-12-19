# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""
Text chunker test cases
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.retrieval import TextChunker
from openjiuwen.core.retrieval import Document
from openjiuwen.core.common.exception.errors import BaseError


class TestTextChunker:
    """Text chunker tests"""

    @staticmethod
    @pytest.mark.parametrize("chunk_unit", ["token", "char"])
    def test_chunk_documents_zero_overlap(chunk_unit):
        text = "Alpha opens. Bravo builds. Charlie checks. Delta documents. Echo ends. Foxtrot finishes."
        chunker = TextChunker(
            chunk_size=10, chunk_overlap=0, chunk_unit=chunk_unit,
            embed_model=SimpleNamespace(tokenizer=str.split),
        )
        chunks = chunker.chunk_documents([Document(id_="doc_zero", text=text, metadata={"source": "example"})])

        assert len(chunks) > 1
        assert "".join(chunk.text for chunk in chunks) == text
        assert all(chunk.doc_id == "doc_zero" and chunk.metadata["source"] == "example" for chunk in chunks)
        assert [chunk.metadata["chunk_index"] for chunk in chunks] == list(range(len(chunks)))
        assert all(chunk.metadata["total_chunks"] == len(chunks) for chunk in chunks)

    @staticmethod
    def test_init_with_char_unit():
        """Test initialization with character unit"""
        chunker = TextChunker(chunk_size=512, chunk_overlap=50, chunk_unit="char")
        assert chunker.chunk_size == 512
        assert chunker.chunk_overlap == 50
        assert isinstance(chunker.chunker, type(chunker.get_chunker(512, 50, "char", None)))

    @staticmethod
    def test_init_with_token_unit_no_tiktoken():
        """Test initialization with token unit but tiktoken unavailable"""
        with patch("openjiuwen.core.retrieval.indexing.processor.chunker.chunking.tiktoken", None):
            with pytest.raises(BaseError, match="requires embed_model with tokenizer or tiktoken"):
                TextChunker(
                    chunk_size=512,
                    chunk_overlap=50,
                    chunk_unit="token",
                )

    @staticmethod
    def test_init_with_preprocess_options():
        """Test initialization with preprocess options"""
        chunker = TextChunker(
            chunk_size=512,
            chunk_overlap=50,
            preprocess_options={
                "normalize_whitespace": True,
                "remove_url_email": True,
            },
        )
        assert len(chunker.pipeline.preprocessors) == 2

    @staticmethod
    def test_init_with_normalize_whitespace():
        """Test initialization with whitespace normalization"""
        chunker = TextChunker(
            chunk_size=512,
            chunk_overlap=50,
            preprocess_options={"normalize_whitespace": True},
        )
        assert len(chunker.pipeline.preprocessors) == 1

    @staticmethod
    def test_init_with_remove_url_email():
        """Test initialization with URL/email removal"""
        chunker = TextChunker(
            chunk_size=512,
            chunk_overlap=50,
            preprocess_options={"remove_url_email": True},
        )
        assert len(chunker.pipeline.preprocessors) == 1

    @staticmethod
    def test_init_without_preprocess_options():
        """Test initialization without preprocess options"""
        chunker = TextChunker(chunk_size=512, chunk_overlap=50)
        assert len(chunker.pipeline.preprocessors) == 0

    @staticmethod
    def test_chunk_documents_with_preprocessing():
        """Test chunking documents (with preprocessing)"""
        chunker = TextChunker(
            chunk_size=100,
            chunk_overlap=10,
            preprocess_options={"normalize_whitespace": True},
        )
        documents = [
            Document(
                id_="doc_1",
                text="This   is   document   1",
                metadata={"source": "test"},
            ),
        ]
        chunks = chunker.chunk_documents(documents)
        assert len(chunks) > 0
        # Verify whitespace is normalized
        assert "   " not in chunks[0].text
        assert all(chunk.doc_id == "doc_1" for chunk in chunks)
        assert all("chunk_index" in chunk.metadata for chunk in chunks)

    @staticmethod
    def test_chunk_documents_without_preprocessing():
        """Test chunking documents (without preprocessing)"""
        chunker = TextChunker(chunk_size=100, chunk_overlap=10)
        documents = [
            Document(
                id_="doc_1",
                text="This is document 1",
                metadata={"source": "test"},
            ),
        ]
        chunks = chunker.chunk_documents(documents)
        assert len(chunks) > 0
        assert all(chunk.doc_id == "doc_1" for chunk in chunks)

    @staticmethod
    def test_chunk_documents_multiple_docs():
        """Test chunking multiple documents"""
        chunker = TextChunker(chunk_size=100, chunk_overlap=10)
        documents = [
            Document(id_="doc_1", text="This is document 1"),
            Document(id_="doc_2", text="This is document 2"),
        ]
        chunks = chunker.chunk_documents(documents)
        assert len(chunks) > 0
        doc_ids = {chunk.doc_id for chunk in chunks}
        assert "doc_1" in doc_ids
        assert "doc_2" in doc_ids

    @staticmethod
    def test_chunk_documents_preserves_metadata():
        """Test preserving metadata"""
        chunker = TextChunker(chunk_size=100, chunk_overlap=10)
        documents = [
            Document(
                id_="doc_1",
                text="This is document 1",
                metadata={"source": "test", "author": "test_author"},
            ),
        ]
        chunks = chunker.chunk_documents(documents)
        assert len(chunks) > 0
        assert all("source" in chunk.metadata for chunk in chunks)
        assert all(chunk.metadata["source"] == "test" for chunk in chunks)
        assert all("author" in chunk.metadata for chunk in chunks)

    @staticmethod
    def test_get_chunker_char_unit():
        """Test getting character chunker"""
        chunker = TextChunker(chunk_size=512, chunk_overlap=50)
        result = chunker.get_chunker(512, 50, "char", None)
        from openjiuwen.core.retrieval import CharChunker

        assert isinstance(result, CharChunker)

    @staticmethod
    def test_get_chunker_token_unit_adjusts_size():
        """Test token chunker automatically adjusts size"""
        mock_tokenizer = MagicMock()
        mock_tokenizer.model_max_length = 256
        mock_embed_model = MagicMock()
        mock_embed_model.tokenizer = mock_tokenizer

        chunker = TextChunker(chunk_size=512, chunk_overlap=50)
        result = chunker.get_chunker(512, 50, "token", mock_embed_model)
        # chunk_size should be adjusted to 256
        assert result.chunk_size == 256
