# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Async client for OpenAI's native Decisions resource."""

from __future__ import annotations

from types import TracebackType
from typing import Self, Unpack

import httpx

try:
    from openai import Omit, omit
    from openai.types.decision import Decision
    from openai.types.decision_create_params import DecisionCreateParams
except ImportError as exc:
    raise ImportError("OpenAI Decisions requires the openjiuwen[openai-decisions] extra.") from exc

from openjiuwen.core.foundation.llm.utils.request_encoding import create_encoding_aware_openai_client

__all__ = ["OpenAIDecisionsClient"]


class OpenAIDecisionsClient:
    """Submit native predicate, choice and score questions to an OpenAI endpoint.

    Supply the API base including its version prefix. An explicit `None` key
    selects unauthenticated access to a gateway. An injected transport remains
    owned by its caller.
    """

    def __init__(
        self,
        *,
        api_key: str | None,
        api_base: str = "https://api.openai.com/v1",
        timeout: float = 120.0,
        max_retries: int = 0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = create_encoding_aware_openai_client(
            api_key=api_key or "unused",
            base_url=api_base,
            organization="",
            project="",
            timeout=timeout,
            max_retries=max_retries,
            http_client=http_client,
        )
        self._owns_transport = http_client is None
        # The SDK merges process-wide OpenAI headers even with an explicit key.
        # Only the credentials selected for this endpoint should reach it.
        self._headers: dict[str, str | Omit] = dict.fromkeys(
            (name.lower() for name in self._client.default_headers), omit
        )
        self._headers.update(
            {
                "authorization": f"Bearer {api_key}" if api_key else omit,
                "content-type": "application/json",
                "accept": "application/json",
            }
        )

    async def create(self, **params: Unpack[DecisionCreateParams]) -> Decision:
        """Evaluate all questions in one SDK request and return its typed decision."""
        return await self._client.decisions.create(**params, extra_headers=self._headers)

    async def create_raw(self, **params: Unpack[DecisionCreateParams]) -> object:
        """Return the original JSON for callers that validate answers and usage themselves."""
        response = await self._client.decisions.with_raw_response.create(**params, extra_headers=self._headers)
        return response.http_response.json()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Release the HTTP connection pool created by this client."""
        if self._owns_transport:
            await self._client.close()
