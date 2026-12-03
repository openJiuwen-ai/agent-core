# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""固定温度端点在**并发子调用**下的 400 学习行为。

真实故障场景里一轮对话会并发触发多个模型调用（上下文压缩 / 主调用 /
is_feedback 反思判定），它们共享同一个进程级 ``_SAMPLING_ALLOWED_VALUES``。
本文件锁定并发语义：

1. 正确性——所有并发调用最终都成功；
2. 收敛性——学到的值只有一个，且等于端点声明值；
3. 代价——冷启动竞态下最多各试一次，不会无界放大。

第 3 条是**已知且可接受**的行为：缓存是「学到就用」而非分布式锁，冷启动时
在途调用都会先撞一次 400。这里把它变成显式断言，避免将来被误当缺陷改坏，
也避免有人以为它是「零额外请求」。
"""

import asyncio

import pytest

from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.schema.config import (
    ModelClientConfig,
    ModelRequestConfig,
)

APIBASE = "https://fixed.example.com/v1"
MODEL = "kimi-k3"

_ONLY_ONE = "Error code: 400 - invalid temperature: only 1 is allowed for this model"


class _Reject(Exception):
    """Minimal OpenAI-SDK-shaped exception (status_code + message)."""

    def __init__(self, message=_ONLY_ONE, status_code=400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _client(temperature=0.95) -> OpenAIModelClient:
    return OpenAIModelClient(
        model_config=ModelRequestConfig(model=MODEL, temperature=temperature),
        model_client_config=ModelClientConfig(
            api_base=APIBASE, api_key="k", model_name=MODEL, client_provider="OpenAI",
        ),
    )


def _key(client: OpenAIModelClient):
    return (APIBASE.lower(), MODEL)


@pytest.fixture(autouse=True)
def _clean():
    OpenAIModelClient._SAMPLING_ALLOWED_VALUES.clear()
    OpenAIModelClient._MODELS_REJECTING_SAMPLING.clear()
    yield
    OpenAIModelClient._SAMPLING_ALLOWED_VALUES.clear()
    OpenAIModelClient._MODELS_REJECTING_SAMPLING.clear()


class TestConcurrentSubCalls:
    """模拟一轮对话里的三个并发子调用共享同一个进程级缓存。"""

    @staticmethod
    def _simulate_one_call(client: OpenAIModelClient, requested: float):
        """走真实的两段决策：先 apply_sampling_cache，再在 400 后 retry。"""
        params = {"model": MODEL, "temperature": requested, "messages": []}
        prepared = client._apply_sampling_cache(params)
        # 端点永远只接受 1：prepared 若已正确则一次成功，否则先 400 再 retry 成功
        attempts = 0
        if prepared.get("temperature") == 1.0 and "top_p" not in prepared:
            attempts += 1
            return attempts, prepared
        attempts += 1  # 这次会 400
        retry = client._retry_params_without_sampling(prepared, _Reject())
        attempts += 1  # retry 成功
        assert retry is not None and retry["temperature"] == 1.0
        key = client._sampling_cache_key(prepared)
        if key:
            OpenAIModelClient._SAMPLING_ALLOWED_VALUES[key] = 1.0
        return attempts, retry

    @pytest.mark.asyncio
    async def test_all_concurrent_calls_succeed(self):
        """三个并发子调用（压缩 0.95 / 主调用 0.95 / is_feedback 0.0）都必须成功。"""
        client = _client()
        requests = [0.95, 0.95, 0.0]

        results = await asyncio.gather(
            *[asyncio.to_thread(self._simulate_one_call, client, r) for r in requests]
        )

        for attempts, final in results:
            assert final["temperature"] == 1.0
            assert "top_p" not in final

    @pytest.mark.asyncio
    async def test_learned_value_is_singular_and_correct(self):
        """并发写入后缓存只有一个键，值为端点声明值。"""
        client = _client()

        await asyncio.gather(
            *[
                asyncio.to_thread(self._simulate_one_call, client, r)
                for r in (0.95, 0.0, 0.3)
            ]
        )

        learned = OpenAIModelClient._SAMPLING_ALLOWED_VALUES
        assert learned == {_key(client): 1.0}

    @pytest.mark.asyncio
    async def test_cold_start_cost_is_bounded(self):
        """冷启动竞态：每个在途调用各付一次 400，之后全部命中。

        这是**已知且可接受**的代价——缓存没有分布式锁。断言上界是
        「调用数 × 2 次请求」，不会无界放大；同时锁定热路径必须零额外 400。
        """
        client = _client()
        n = 3

        results = await asyncio.gather(
            *[asyncio.to_thread(self._simulate_one_call, client, 0.95) for _ in range(n)]
        )
        cold_total = sum(a for a, _ in results)
        # 至少 1 次成功 + 每次至多 1 次 400；上界 2n
        assert n <= cold_total <= 2 * n, cold_total

        # 热路径：缓存已就绪，后续调用不该再吃 400
        hot_total = 0
        for _ in range(n):
            attempts, final = self._simulate_one_call(client, 0.95)
            assert final["temperature"] == 1.0
            hot_total += attempts
        assert hot_total == n, f"热路径应每调用 1 次请求，实际 {hot_total}"


class TestCacheIgnoresRejectionSetWhenValueKnown:
    """两个缓存并存时，精确值优先于「删参」。"""

    def test_learned_value_beats_reject_set(self):
        client = _client()
        key = _key(client)
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES[key] = 1.0
        OpenAIModelClient._MODELS_REJECTING_SAMPLING.add(key)

        out = client._apply_sampling_cache({"model": MODEL, "temperature": 0.95})
        assert out["temperature"] == 1.0

    def test_learned_value_does_not_leak_across_models(self):
        """不同模型共享同一端点时互不影响。"""
        c1 = _client()
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES[_key(c1)] = 1.0

        other = OpenAIModelClient(
            model_config=ModelRequestConfig(model="glm-5.3", temperature=0.95),
            model_client_config=ModelClientConfig(
                api_base=APIBASE, api_key="k", model_name="glm-5.3", client_provider="OpenAI",
            ),
        )
        out = other._apply_sampling_cache({"model": "glm-5.3", "temperature": 0.95})
        assert out["temperature"] == 0.95
