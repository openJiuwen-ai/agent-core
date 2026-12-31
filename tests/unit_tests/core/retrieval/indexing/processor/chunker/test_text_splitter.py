# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""
Text splitter test cases
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.retrieval import TextSplitter, CharSplitter, IndexSentenceSplitter, TextChunker
from openjiuwen.core.retrieval import Document, TextChunk


@pytest.fixture
def local_hf_tokenizer():
    tokenizers = pytest.importorskip("tokenizers")
    transformers = pytest.importorskip("transformers")
    words = [f"word{i}" for i in range(24)]
    vocabulary = {"[UNK]": 0, **{word: index + 1 for index, word in enumerate(words)}}
    backend = tokenizers.Tokenizer(tokenizers.models.WordLevel(vocabulary, unk_token="[UNK]"))
    backend.pre_tokenizer = tokenizers.pre_tokenizers.WhitespaceSplit()
    return transformers.PreTrainedTokenizerFast(tokenizer_object=backend, unk_token="[UNK]", model_max_length=8)


class ConcreteTextSplitter(TextSplitter):
    """Concrete text splitter implementation for testing abstract base class"""

    def split(self, text):
        return [TextChunk(id_="1", text=text.text[:10], doc_id=text.id_)]


class TestTextSplitter:
    """Text splitter abstract base class tests"""

    @staticmethod
    def test_cannot_instantiate_abstract_class():
        """Test cannot directly instantiate abstract class"""
        with pytest.raises(TypeError):
            TextSplitter()


class TestCharSplitter:
    """Character splitter tests"""

    @staticmethod
    def test_init_with_defaults():
        """Test initialization with default values"""
        splitter = CharSplitter()
        assert splitter.chunk_size == 200  # DEFAULT_CHAR_CHUNK_SIZE
        assert splitter.chunk_overlap == 40  # DEFAULT_CHAR_CHUNK_OVERLAP

    @staticmethod
    def test_init_with_custom_values():
        """Test initialization with custom values"""
        splitter = CharSplitter(chunk_size=512, chunk_overlap=50)
        assert splitter.chunk_size == 512
        assert splitter.chunk_overlap == 50

    @staticmethod
    def test_init_overlap_adjusted():
        """Test automatic overlap size adjustment"""
        # Overlap size should be less than chunk size
        splitter = CharSplitter(chunk_size=100, chunk_overlap=150)
        assert splitter.chunk_overlap < splitter.chunk_size

    @staticmethod
    def test_init_overlap_negative():
        """Test negative overlap size"""
        splitter = CharSplitter(chunk_size=100, chunk_overlap=-10)
        assert splitter.chunk_overlap >= 0

    @staticmethod
    def test_init_chunk_size_minimum():
        """Test minimum chunk size"""
        splitter = CharSplitter(chunk_size=0)
        assert splitter.chunk_size >= 1

    @staticmethod
    def test_split_short_text():
        """Test splitting short text"""
        splitter = CharSplitter(chunk_size=100, chunk_overlap=10)
        doc = Document(id_="doc_1", text="Short text")
        chunks = splitter.split(doc)
        assert len(chunks) == 1
        assert chunks[0].text == "Short text"
        assert chunks[0].doc_id == "doc_1"

    @staticmethod
    def test_split_long_text():
        """Test splitting long text"""
        splitter = CharSplitter(chunk_size=10, chunk_overlap=2)
        text = "This is a longer text that needs to be split into multiple chunks"
        doc = Document(id_="doc_1", text=text)
        chunks = splitter.split(doc)
        assert len(chunks) > 1
        # Verify all chunks belong to the same document
        assert all(chunk.doc_id == "doc_1" for chunk in chunks)

    @staticmethod
    def test_split_with_overlap():
        """Test splitting with overlap"""
        splitter = CharSplitter(chunk_size=10, chunk_overlap=3)
        text = "This is a test text for splitting"
        doc = Document(id_="doc_1", text=text)
        chunks = splitter.split(doc)
        assert len(chunks) > 1
        # Verify there is overlap (by checking adjacent chunk content)
        if len(chunks) > 1:
            # End of first chunk should appear at start of second chunk
            first_end = chunks[0].text[-3:]
            second_start = chunks[1].text[:3]
            # Due to overlap, they should have some overlap
            assert len(first_end) == 3
            assert len(second_start) >= 3

    @staticmethod
    def test_split_preserves_metadata():
        """Test preserving metadata"""
        splitter = CharSplitter(chunk_size=10, chunk_overlap=2)
        doc = Document(
            id_="doc_1",
            text="This is a test",
            metadata={"source": "test", "author": "test_author"},
        )
        chunks = splitter.split(doc)
        assert len(chunks) > 0
        assert all("source" in chunk.metadata for chunk in chunks)
        assert all(chunk.metadata["source"] == "test" for chunk in chunks)


    @staticmethod
    def test_split_no_duplicate_tail_chunk():
        """No extra trailing chunk once a chunk already covers the end of the text (#2631)"""
        splitter = CharSplitter(chunk_size=5, chunk_overlap=2)
        chunks = splitter.split(Document(id_="doc_1", text="ABCDE"))
        assert [c.text for c in chunks] == ["ABCDE"]

        chunks = splitter.split(Document(id_="doc_1", text="ABCDEFGH"))
        assert [c.text for c in chunks] == ["ABCDE", "DEFGH"]

        # A final chunk is still produced when it adds characters not covered before
        chunks = splitter.split(Document(id_="doc_1", text="ABCDEF"))
        assert [c.text for c in chunks] == ["ABCDE", "DEF"]


class TestIndexSentenceSplitter:
    """Index sentence splitter tests"""

    @staticmethod
    @pytest.mark.parametrize("chunk_size, overlap", [(4, 0), (8, 0), (16, 1), (None, 1)])
    def test_hf_long_sentence_preserves_all_tokens(local_hf_tokenizer, chunk_size, overlap):
        words = [f"word{i}" for i in range(24)]
        splitter = IndexSentenceSplitter(
            tokenizer=local_hf_tokenizer, chunk_size=chunk_size, chunk_overlap=overlap, language="en"
        )
        chunks = splitter.split(Document(id_="long", text=" ".join(words), metadata={"source": "local"}))
        size = min(chunk_size, 8) if chunk_size is not None else 8
        expected = [words[start:start + size] for start in range(0, len(words), size - overlap)]

        assert [chunk.text.split() for chunk in chunks] == expected
        assert all(chunk.doc_id == "long" and chunk.metadata["source"] == "local" for chunk in chunks)
        assert all(len(local_hf_tokenizer.encode(chunk.text, add_special_tokens=False)) <= size for chunk in chunks)

    @staticmethod
    @pytest.mark.parametrize("chunk_size", [4, 8, 16])
    def test_hf_document_chunking_preserves_all_tokens(local_hf_tokenizer, chunk_size):
        words = [f"word{i}" for i in range(24)]
        chunker = TextChunker(
            chunk_unit="token", chunk_size=chunk_size, chunk_overlap=0,
            embed_model=SimpleNamespace(tokenizer=local_hf_tokenizer),
        )
        chunks = chunker.chunk_documents([Document(id_="long", text=" ".join(words), metadata={"source": "local"})])
        size = min(chunk_size, 8)

        assert [chunk.text.split() for chunk in chunks] == [words[start:start + size] for start in range(0, 24, size)]
        assert all(chunk.doc_id == "long" and chunk.metadata["source"] == "local" for chunk in chunks)
        assert [chunk.metadata["chunk_index"] for chunk in chunks] == list(range(len(chunks)))
        assert all(chunk.metadata["total_chunks"] == len(chunks) for chunk in chunks)

    @staticmethod
    @pytest.mark.parametrize("text", ["", "word0 word1 word2"])
    def test_hf_short_input_unchanged(local_hf_tokenizer, text):
        splitter = IndexSentenceSplitter(
            tokenizer=local_hf_tokenizer, chunk_size=4, chunk_overlap=0, language="en"
        )
        chunks = splitter.split(Document(text=text))
        assert [chunk.text for chunk in chunks] == ([text] if text else [])

    @staticmethod
    @pytest.mark.parametrize("overlap, expected_overlap, second_start", [(0, 0, 10), (None, 2, 8), (4, 4, 6)])
    def test_explicit_chunk_overlap(overlap, expected_overlap, second_start):
        text = "Alpha opens. Bravo builds. Charlie checks. Delta documents. Echo ends. Foxtrot finishes."
        splitter = IndexSentenceSplitter(
            tokenizer=str.split, chunk_size=10, chunk_overlap=overlap, language="en"
        )
        chunks = splitter.split(Document(id_="doc_overlap", text=text))

        assert splitter._splitter.chunk_overlap == expected_overlap
        assert [chunk.text.split() for chunk in chunks] == [text.split()[:10], text.split()[second_start:]]
        assert all(chunk.doc_id == "doc_overlap" for chunk in chunks)

    @staticmethod
    def test_zero_overlap_long_sentence():
        class Tokenizer:
            model_max_length = 100

            def encode(self, text, **kwargs):
                return text.split()

            def decode(self, tokens, **kwargs):
                return " ".join(tokens)

        words = [f"word{i}" for i in range(12)]
        splitter = IndexSentenceSplitter(
            tokenizer=Tokenizer(), chunk_size=5, chunk_overlap=0, language="en"
        )
        chunks = splitter.split(Document(text=" ".join(words)))

        assert [chunk.text.split() for chunk in chunks] == [words[:5], words[5:10], words[10:]]

    @staticmethod
    def test_init_with_default_splitter_config():
        """Test initialization with default splitter configuration"""

        def tokenize_fn(x):
            return x.split()

        mock_tokenizer = MagicMock()
        mock_tokenizer.tokenize = tokenize_fn

        with patch(
            "openjiuwen.core.retrieval.indexing.processor.chunker.text_splitter.SentenceSplitter"
        ) as mock_sentence_splitter_class:
            mock_sentence_splitter = MagicMock()
            mock_sentence_splitter_class.return_value = mock_sentence_splitter

            splitter = IndexSentenceSplitter(tokenizer=mock_tokenizer)
            # Verify default configuration is used
            call_args = mock_sentence_splitter_class.call_args
            assert call_args is not None

    @staticmethod
    def test_split_with_document():
        """Test splitting document"""

        def tokenize_fn(x):
            return x.split()

        mock_tokenizer = MagicMock()
        mock_tokenizer.tokenize = tokenize_fn

        with patch(
            "openjiuwen.core.retrieval.indexing.processor.chunker.text_splitter.SentenceSplitter"
        ) as mock_sentence_splitter_class:
            mock_sentence_splitter = MagicMock()
            mock_node1 = TextChunk(id_="1", text="chunk 1", doc_id="doc_1")
            mock_node2 = TextChunk(id_="2", text="chunk 2", doc_id="doc_1")
            mock_sentence_splitter.get_nodes_from_documents.return_value = [
                mock_node1,
                mock_node2,
            ]
            mock_sentence_splitter_class.return_value = mock_sentence_splitter

            splitter = IndexSentenceSplitter(tokenizer=mock_tokenizer)
            doc = Document(id_="doc_1", text="This is a test")
            chunks = splitter.split(doc)
            assert len(chunks) == 2
            mock_sentence_splitter.get_nodes_from_documents.assert_called_once()

    @staticmethod
    def test_split_with_text_chunk():
        """Test splitting text chunk"""

        def tokenize_fn(x):
            return x.split()

        mock_tokenizer = MagicMock()
        mock_tokenizer.tokenize = tokenize_fn

        with patch(
            "openjiuwen.core.retrieval.indexing.processor.chunker.text_splitter.SentenceSplitter"
        ) as mock_sentence_splitter_class:
            mock_sentence_splitter = MagicMock()
            mock_node = TextChunk(id_="1", text="chunk", doc_id="doc_1")
            mock_sentence_splitter.get_nodes_from_documents.return_value = [mock_node]
            mock_sentence_splitter_class.return_value = mock_sentence_splitter

            splitter = IndexSentenceSplitter(tokenizer=mock_tokenizer)
            text_chunk = TextChunk(id_="1", text="This is a test", doc_id="doc_1")
            chunks = splitter.split(text_chunk)
            assert len(chunks) == 1

    @staticmethod
    def test_init_passes_tokenizer_dec_when_encode_and_decode():
        """HuggingFace-style tokenizer should receive a decode callable for long-segment splits."""

        class _Tok:
            model_max_length = 512

            def encode(self, text, **kwargs):
                if not (text and text.strip()):
                    return []
                return text.split()

            def decode(self, ids, **kwargs):
                return " ".join(ids)

        tok = _Tok()
        with patch(
            "openjiuwen.core.retrieval.indexing.processor.chunker.text_splitter.SentenceSplitter"
        ) as mock_sentence_splitter_class:
            IndexSentenceSplitter(tokenizer=tok, chunk_size=64, chunk_overlap=8)
            kwargs = mock_sentence_splitter_class.call_args.kwargs
            assert kwargs.get("tokenizer_dec") is not None
            assert callable(kwargs["tokenizer_dec"])
            assert kwargs.get("tokenizer") is not tok

    @staticmethod
    def test_init_tokenizer_dec_none_when_only_tokenize():
        """tokenize()-only models do not get a decode wrapper."""

        class TokenizeOnly:
            model_max_length = 512

            def tokenize(self, x):
                return x.split()

        with patch(
            "openjiuwen.core.retrieval.indexing.processor.chunker.text_splitter.SentenceSplitter"
        ) as mock_sentence_splitter_class:
            IndexSentenceSplitter(tokenizer=TokenizeOnly(), chunk_size=64, chunk_overlap=8)
            kwargs = mock_sentence_splitter_class.call_args.kwargs
            assert kwargs.get("tokenizer_dec") is None

    @staticmethod
    def test_split_long_single_sentence_multiple_chunks_integration():
        """End-to-end: one over-limit sentence yields multiple TextChunks when decode is available."""
        long_sent = " ".join([f"w{i}" for i in range(30)])

        class _Tok:
            model_max_length = 1024

            def encode(self, text, **kwargs):
                if not (text and text.strip()):
                    return []
                return text.split()

            def decode(self, ids, **kwargs):
                return " ".join(ids)

        with patch(
            "openjiuwen.core.retrieval.indexing.processor.splitter.splitter.Segmenter"
        ) as seg_cls:
            seg = MagicMock()
            seg.segment.return_value = [long_sent]
            seg_cls.return_value = seg

            splitter = IndexSentenceSplitter(
                tokenizer=_Tok(),
                chunk_size=8,
                chunk_overlap=2,
                language="en",
            )
            doc = Document(id_="doc_long", text=long_sent, metadata={"k": "v"})
            chunks = splitter.split(doc)

        assert len(chunks) > 1
        assert all(c.doc_id == "doc_long" for c in chunks)
        assert all(c.metadata.get("k") == "v" for c in chunks)
        covered = set()
        for c in chunks:
            covered.update(c.text.split())
        assert covered == set(long_sent.split())
