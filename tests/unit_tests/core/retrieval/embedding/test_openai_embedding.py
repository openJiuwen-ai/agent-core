# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""
OpenAI embedding model implementation test cases
"""

import base64
import os
from unittest.mock import AsyncMock, Mock

import httpx
import numpy as np
import openai
import pytest
from openai.types import Embedding

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.retrieval import EmbeddingConfig, OpenAIEmbedding


@pytest.fixture
def embedding_config():
    """Create embedding model configuration"""
    return EmbeddingConfig(
        model_name="test-model",
        api_key="test-api-key",
        base_url="https://api.example.com/v1/embeddings",
    )


@pytest.fixture
def embedding_config_no_key():
    """Create embedding model configuration without API key"""
    return EmbeddingConfig(
        model_name="test-model",
        base_url="https://api.example.com/v1/embeddings",
    )


class TestOpenAIEmbedding:
    """API embedding model tests"""

    @classmethod
    def test_init_with_api_key(cls, embedding_config):
        """Test initialization with API key"""
        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        assert model.model_name == "test-model"
        assert model.api_key == "test-api-key"
        assert model.api_url == "https://api.example.com/v1"

    @classmethod
    def test_init_without_api_key(cls, embedding_config_no_key):
        """Test initialization without API key"""
        os.environ.pop("OPENAI_API_KEY", None)
        with pytest.raises(openai.OpenAIError):
            model = OpenAIEmbedding(timeout=1, config=embedding_config_no_key)
            del model

    @classmethod
    def test_init_with_extra_headers(cls, embedding_config):
        """Test initialization with extra headers"""
        extra_headers = {"X-Custom-Header": "custom-value"}
        model = OpenAIEmbedding(timeout=1, config=embedding_config, extra_headers=extra_headers)
        del model

    @classmethod
    def test_init_with_custom_params(cls, embedding_config):
        """Test initialization with custom parameters"""
        model = OpenAIEmbedding(
            config=embedding_config,
            timeout=120,
            max_retries=5,
            max_batch_size=16,
        )
        assert model.timeout == 120
        assert model.max_retries == 5
        assert model.max_batch_size == 16

    @pytest.mark.asyncio
    async def test_embed_query_success_embedding_format(self, embedding_config):
        """Test embedding query text successfully (embedding format)"""
        mock_response = Mock(data=[Mock(embedding=[0.1] * 384)])

        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        embedding = await model.embed_query("test query")
        assert len(embedding) == 384
        assert all(isinstance(x, float) for x in embedding)

    @pytest.mark.asyncio
    async def test_embed_query_success_embedding_base64(self, embedding_config):
        """Test embedding query text successfully (embedding base64)"""
        raw_array = np.array([0.1] * 384, dtype=np.float32)
        b64_array = base64.b64encode(raw_array.tobytes()).decode()
        mock_response = Mock(data=[Mock(embedding=b64_array)])

        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        embedding = await model.embed_query("test query", encoding_format="base64")
        assert len(embedding) == 384
        assert all(isinstance(x, float) for x in embedding)
        assert np.allclose(raw_array.tolist(), embedding, rtol=0.001, atol=0.001)

    @pytest.mark.asyncio
    async def test_embed_query_success_embeddings_format(self, embedding_config):
        """Test embedding query text successfully (embeddings format)"""
        mock_response = Mock(data=[Mock(embedding=[0.1] * 384)])

        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        embedding = await model.embed_query("test query")
        assert len(embedding) == 384

    @pytest.mark.asyncio
    async def test_embed_query_success_data_format(self, embedding_config):
        """Test embedding query text successfully (data format)"""
        mock_response = Mock(data=[Mock(embedding=[0.1] * 384)])

        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        embedding = await model.embed_query("test query")
        assert len(embedding) == 384

    @pytest.mark.asyncio
    async def test_embed_query_empty_text(self, embedding_config):
        """Test embedding empty text"""
        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        with pytest.raises(BaseError, match="Empty text provided"):
            await model.embed_query("   ")

    @pytest.mark.asyncio
    async def test_embed_query_retry_on_failure(self, embedding_config):
        """Test retry on request failure"""
        mock_request = httpx.Request("get", "")

        # First attempt fails, second succeeds
        model = OpenAIEmbedding(timeout=1, config=embedding_config, max_retries=3)
        model.async_client.embeddings.create = AsyncMock()
        model.async_client.embeddings.create.side_effect = [
            openai.APIConnectionError(message="Connection error", request=mock_request),
            Mock(data=[Mock(embedding=[0.1] * 384)]),
        ]
        embedding = await model.embed_query("test query")
        assert len(embedding) == 384
        assert model.async_client.embeddings.create.call_count == 2

    @pytest.mark.asyncio
    async def test_embed_query_max_retries_exceeded(self, embedding_config):
        """Test exceeding maximum retry count"""
        mock_request = httpx.Request("get", "")

        model = OpenAIEmbedding(timeout=1, config=embedding_config, max_retries=2)
        model.async_client.embeddings.create = AsyncMock()
        model.async_client.embeddings.create.side_effect = openai.APIConnectionError(
            message="Connection error", request=mock_request
        )
        with pytest.raises(BaseError, match="reason: Connection error"):
            await model.embed_query("test query")
        assert model.async_client.embeddings.create.call_count == 2

    @pytest.mark.asyncio
    async def test_embed_query_invalid_response_format(self, embedding_config):
        """Test invalid response format"""
        mock_response = Mock(data={"invalid": "format"})

        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        with pytest.raises(BaseError, match="No embeddings in response"):
            await model.embed_query("test query")

    @pytest.mark.asyncio
    async def test_embed_documents_success(self, embedding_config):
        """Test embedding document list successfully"""
        mock_data = [Embedding(index=-1, embedding=[x / 10] * 384, object="embedding") for x in range(1, 4)]
        mock_response = Mock(data=mock_data)

        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        texts = ["text 1", "text 2", "text 3"]
        embeddings = await model.embed_documents(texts)
        assert len(embeddings) == 3
        assert all(len(emb) == 384 for emb in embeddings)

    @pytest.mark.asyncio
    async def test_embed_documents_with_batching(self, embedding_config):
        """Test batch embedding documents"""
        mock_data = [Embedding(index=-1, embedding=[0.1] * 384, object="embedding")]
        mock_response = Mock(data=mock_data)

        model = OpenAIEmbedding(timeout=1, config=embedding_config, max_batch_size=1)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        texts = ["text 1", "text 2", "text 3", "text 4"]
        embeddings = await model.embed_documents(texts, batch_size=1)
        # Should process in 4 batches
        assert model.async_client.embeddings.create.call_count == 4
        assert len(embeddings) == 4

    @pytest.mark.asyncio
    async def test_embed_documents_respects_max_batch_size(self, embedding_config):
        """Test respecting maximum batch size"""
        mock_data = [Embedding(index=-1, embedding=[0.1] * 384, object="embedding")]
        mock_response = Mock(data=mock_data)

        model = OpenAIEmbedding(timeout=1, config=embedding_config, max_batch_size=2)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        texts = ["text 1", "text 2", "text 3"]
        # Even if batch_size=5 is specified, it should be limited to max_batch_size=2
        embeddings = await model.embed_documents(texts, batch_size=5)
        # Should process in 2 batches (2 + 1)
        assert model.async_client.embeddings.create.call_count == 2

    @pytest.mark.asyncio
    async def test_embed_documents_empty_list(self, embedding_config):
        """Test embedding empty list"""
        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        with pytest.raises(BaseError, match="Empty texts list provided"):
            await model.embed_documents([])

    @pytest.mark.asyncio
    async def test_embed_documents_with_empty_texts(self, embedding_config):
        """Test list containing empty texts"""
        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        with pytest.raises(BaseError, match="chunks are empty"):
            await model.embed_documents(["text 1", "   ", "text 2"])

    @pytest.mark.asyncio
    async def test_embed_documents_all_empty(self, embedding_config):
        """Test all texts are empty"""
        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        with pytest.raises(BaseError):
            await model.embed_documents(["   ", "  ", ""])

    @pytest.mark.asyncio
    async def test_dimension_from_response(self, embedding_config):
        """Test getting dimension from response"""
        mock_response = Mock(data=[Mock(embedding=[0.1] * 768)])

        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
        # First call embed_query to set dimension
        await model.embed_query("test")
        # Dimension should have been retrieved from response
        assert model.dimension == 768

    @pytest.mark.asyncio
    async def test_sdk_clients_disable_internal_retries_no_amplification(self, embedding_config, monkeypatch):
        """OpenAI SDK retries stay disabled and outer retries apply exponential backoff."""
        http_calls = 0
        async_sleeps: list[float] = []
        sync_sleeps: list[float] = []

        async def fake_async_sleep(delay: float) -> None:
            async_sleeps.append(delay)

        monkeypatch.setattr("openjiuwen.core.retrieval.embedding.openai_embedding.asyncio.sleep", fake_async_sleep)
        monkeypatch.setattr("openjiuwen.core.retrieval.embedding.openai_embedding.time.sleep", sync_sleeps.append)

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            return httpx.Response(503, json={"error": {"message": "overloaded"}}, request=request)

        model = OpenAIEmbedding(
            timeout=1,
            config=embedding_config,
            max_retries=3,
            transport=httpx.MockTransport(handler),
        )
        try:
            assert model.async_client.max_retries == 0
            assert model.client.max_retries == 0
            with pytest.raises(BaseError, match="attempts=3/3"):
                await model.embed_query("test query")
            assert http_calls == 3
            assert async_sleeps == [0.5, 1.0]

            http_calls = 0
            with pytest.raises(BaseError, match="attempts=3/3"):
                model.embed_query_sync("test query")
            assert http_calls == 3
            assert sync_sleeps == [0.5, 1.0]
        finally:
            await model.aclose()

    @pytest.mark.asyncio
    async def test_retry_honors_retry_after_header_async_and_sync(self, embedding_config, monkeypatch):
        """429 Retry-After / retry-after-ms headers override default backoff."""
        async_sleeps: list[float] = []
        sync_sleeps: list[float] = []

        async def fake_async_sleep(delay: float) -> None:
            async_sleeps.append(delay)

        monkeypatch.setattr("openjiuwen.core.retrieval.embedding.openai_embedding.asyncio.sleep", fake_async_sleep)
        monkeypatch.setattr("openjiuwen.core.retrieval.embedding.openai_embedding.time.sleep", sync_sleeps.append)

        req = httpx.Request("POST", "https://api.example.com/v1/embeddings")
        err_sec = openai.RateLimitError(
            "rate limited",
            response=httpx.Response(429, headers={"Retry-After": "2.5"}, request=req),
            body=None,
        )
        err_ms = openai.RateLimitError(
            "rate limited",
            response=httpx.Response(429, headers={"retry-after-ms": "1200"}, request=req),
            body=None,
        )
        ok_resp = Mock(data=[Mock(embedding=[0.4] * 4)])
        model = OpenAIEmbedding(timeout=10, config=embedding_config, max_retries=3)
        try:
            model.async_client.embeddings.create = AsyncMock(side_effect=[err_sec, ok_resp])
            assert await model.embed_query("hello") == [0.4] * 4
            assert async_sleeps == [2.5]

            model.client.embeddings.create = Mock(side_effect=[err_ms, ok_resp])
            assert model.embed_query_sync("hello") == [0.4] * 4
            assert sync_sleeps == [1.2]
        finally:
            await model.aclose()

    @pytest.mark.asyncio
    async def test_max_retries_zero_runs_single_attempt_async_and_sync(self, embedding_config):
        """max_retries=0 still performs one attempt instead of hitting unreachable error."""
        mock_response = Mock(data=[Mock(embedding=[0.2] * 4)])
        model = OpenAIEmbedding(timeout=1, config=embedding_config, max_retries=0)
        try:
            model.async_client.embeddings.create = AsyncMock(return_value=mock_response)
            model.client.embeddings.create = Mock(return_value=mock_response)

            assert await model.embed_query("hello") == [0.2] * 4
            assert model.async_client.embeddings.create.call_count == 1

            assert model.embed_query_sync("hello") == [0.2] * 4
            assert model.client.embeddings.create.call_count == 1

            req = httpx.Request("POST", "https://api.example.com/v1/embeddings")
            model.async_client.embeddings.create = AsyncMock(
                side_effect=openai.APIConnectionError(message="down", request=req)
            )
            with pytest.raises(BaseError, match="attempts=1/1, max_retries=0"):
                await model.embed_query("hello")
        finally:
            await model.aclose()

    @pytest.mark.asyncio
    async def test_permanent_4xx_fails_fast_while_429_retries(self, embedding_config, monkeypatch):
        """Permanent 4xx errors fail immediately; transient 429 errors still retry."""
        async def fake_async_sleep(_delay: float) -> None:
            return None

        monkeypatch.setattr("openjiuwen.core.retrieval.embedding.openai_embedding.asyncio.sleep", fake_async_sleep)
        req = httpx.Request("POST", "https://api.example.com/v1/embeddings")
        auth_err = openai.AuthenticationError(
            "invalid api key",
            response=httpx.Response(401, request=req),
            body=None,
        )
        rate_err = openai.RateLimitError(
            "rate limited",
            response=httpx.Response(429, request=req),
            body=None,
        )
        model = OpenAIEmbedding(timeout=1, config=embedding_config, max_retries=3)
        try:
            model.async_client.embeddings.create = AsyncMock(side_effect=auth_err)
            with pytest.raises(BaseError):
                await model.embed_query("hello")
            assert model.async_client.embeddings.create.call_count == 1

            model.client.embeddings.create = Mock(side_effect=auth_err)
            with pytest.raises(BaseError):
                model.embed_query_sync("hello")
            assert model.client.embeddings.create.call_count == 1

            model.async_client.embeddings.create = AsyncMock(
                side_effect=[rate_err, Mock(data=[Mock(embedding=[0.5] * 4)])]
            )
            assert await model.embed_query("hello") == [0.5] * 4
            assert model.async_client.embeddings.create.call_count == 2
        finally:
            await model.aclose()

    @pytest.mark.asyncio
    async def test_aclose_and_close_release_underlying_clients(self, embedding_config):
        """aclose() closes async and sync HTTP clients cleanly and idempotently."""
        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        assert not model.async_client.is_closed()
        assert not model.client.is_closed()
        await model.aclose()
        assert model.async_client.is_closed()
        assert model.client.is_closed()
        await model.aclose()

    @pytest.mark.asyncio
    async def test_aclose_still_closes_sync_client_when_async_close_fails(self, embedding_config):
        """If async_client.close() raises, finally still tears down sync client and executor."""
        model = OpenAIEmbedding(timeout=1, config=embedding_config)
        _ = model.executor
        model.async_client.close = AsyncMock(side_effect=RuntimeError("close boom"))
        with pytest.raises(RuntimeError, match="close boom"):
            await model.aclose()
        assert model.client.is_closed()
        assert model._executor is None
