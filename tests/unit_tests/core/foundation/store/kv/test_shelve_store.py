# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""Tests for ShelveStore exclusive-envelope bulk read consistency."""

import pytest

from openjiuwen.core.foundation.store.kv.shelve_store import ShelveStore


@pytest.fixture
def kv_store(tmp_path):
    return ShelveStore(str(tmp_path / "shelve.db"))


class TestExclusiveEnvelopeBulkReads:
    """Bulk reads must unwrap the exclusive_set envelope exactly like get()."""

    @pytest.mark.asyncio
    async def test_get_mget_and_prefix_all_unwrap(self, kv_store):
        await kv_store.exclusive_set("arch:win", "payload-1", expiry=60)
        assert await kv_store.get("arch:win") == "payload-1"
        assert (await kv_store.mget(["arch:win", "missing"]))[0] == "payload-1"
        assert (await kv_store.mget(["arch:win", "missing"]))[1] is None
        assert (await kv_store.get_by_prefix("arch:"))["arch:win"] == "payload-1"

    @pytest.mark.asyncio
    async def test_pipeline_get_unwraps_envelope(self, kv_store):
        await kv_store.exclusive_set("arch:win", "payload-1", expiry=60)
        pipeline = kv_store.pipeline()
        await pipeline.get("arch:win")
        results = await pipeline.execute()
        assert results == ["payload-1"]

    @pytest.mark.asyncio
    async def test_envelope_inner_bytes_value_preserved(self, kv_store):
        await kv_store.exclusive_set("arch:bytes", b"raw-bytes", expiry=60)
        assert await kv_store.get("arch:bytes") == b"raw-bytes"
        assert (await kv_store.mget(["arch:bytes"]))[0] == b"raw-bytes"
        assert (await kv_store.get_by_prefix("arch:"))["arch:bytes"] == b"raw-bytes"

    @pytest.mark.asyncio
    async def test_plain_values_unchanged_by_unwrap(self, kv_store):
        await kv_store.set("plain:str", "hello")
        assert (await kv_store.mget(["plain:str"])) == ["hello"]
        assert (await kv_store.get_by_prefix("plain:"))["plain:str"] == "hello"
