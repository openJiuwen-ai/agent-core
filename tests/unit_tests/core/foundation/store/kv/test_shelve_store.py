# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for ShelveStore TTL expiry, unwrapping, and pipeline behavior."""

import time
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from openjiuwen.core.foundation.store.kv.shelve_store import ShelveStore

_STORE_MODULE = "openjiuwen.core.foundation.store.kv.shelve_store"


@contextmanager
def _clock_advanced_by(seconds: float):
    real_time = time.time
    with patch(f"{_STORE_MODULE}.time.time", lambda: real_time() + seconds):
        yield


class TestShelveStoreExpiryAndUnwrapping:
    @pytest.mark.asyncio
    async def test_exclusive_set_unwraps_value_across_all_read_methods(self, tmp_path):
        store = ShelveStore(str(tmp_path / "kv"))
        assert await store.exclusive_set("p:1", "v1", expiry=60) is True
        await store.set("p:2", "v2")

        assert await store.get("p:1") == "v1"
        assert await store.exists("p:1") is True
        assert await store.mget(["p:1", "p:2", "p:missing"]) == ["v1", "v2", None]
        assert await store.get_by_prefix("p:") == {"p:1": "v1", "p:2": "v2"}

        pipe = store.pipeline()
        await pipe.set("p:3", "v3")
        await pipe.get("p:1")
        await pipe.exists("p:1")
        assert await pipe.execute() == [None, "v1", True]

    @pytest.mark.asyncio
    async def test_expired_keys_are_invisible_across_all_read_methods(self, tmp_path):
        store = ShelveStore(str(tmp_path / "kv"))
        assert await store.exclusive_set("p:exp", "v1", expiry=1) is True
        await store.set("p:live", "v2")

        with _clock_advanced_by(2.0):
            assert await store.get("p:exp") is None
            assert await store.exists("p:exp") is False
            assert await store.mget(["p:exp", "p:live"]) == [None, "v2"]
            assert await store.get_by_prefix("p:") == {"p:live": "v2"}

            pipe = store.pipeline()
            await pipe.get("p:exp")
            await pipe.exists("p:exp")
            assert await pipe.execute() == [None, False]

    @pytest.mark.asyncio
    async def test_zero_expiry_expires_immediately(self, tmp_path):
        store = ShelveStore(str(tmp_path / "kv"))
        assert await store.exclusive_set("p:zero", "v0", expiry=0) is True
        assert await store.get("p:zero") is None
        assert await store.exists("p:zero") is False
