# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for DistributedLock.release with stores that return stored strings
as bytes (Redis without decode_responses): the owner comparison must not
permanently fail and leak the lock until TTL."""

import pytest

from openjiuwen.core.memory.common.distributed_lock import DistributedLock


class FakeKVStore:
    """Minimal KV store: exclusive_set is NX-like, get/delete by key."""

    def __init__(self, decode_responses: bool):
        self.data: dict[str, str | bytes] = {}
        self.decode_responses = decode_responses
        self.deleted: list[str] = []

    async def exclusive_set(self, key: str, value: str, expiry: int | None = None) -> bool:
        if key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str):
        value = self.data.get(key)
        if value is not None and not self.decode_responses:
            value = value.encode("utf-8")
        return value

    async def delete(self, key: str):
        self.deleted.append(key)
        self.data.pop(key, None)


@pytest.mark.asyncio
async def test_release_deletes_when_store_returns_bytes():
    """Redis without decode_responses hands the stored uuid back as bytes:
    release must still recognise itself as the owner and delete the key."""
    store = FakeKVStore(decode_responses=False)
    lock = DistributedLock(store, "test-lock")

    assert await lock.acquire() is True
    await lock.release()
    assert store.deleted == [lock.lock_key]


@pytest.mark.asyncio
async def test_release_deletes_when_store_returns_str():
    store = FakeKVStore(decode_responses=True)
    lock = DistributedLock(store, "test-lock")

    assert await lock.acquire() is True
    await lock.release()
    assert store.deleted == [lock.lock_key]


@pytest.mark.asyncio
async def test_release_keeps_key_owned_by_other_owner():
    store = FakeKVStore(decode_responses=False)
    lock = DistributedLock(store, "test-lock")
    await lock.acquire()
    # Another holder took over after our TTL expired.
    store.data[lock.lock_key] = "someone-else"

    await lock.release()
    assert store.deleted == []


@pytest.mark.asyncio
async def test_release_missing_key_is_silent():
    store = FakeKVStore(decode_responses=False)
    lock = DistributedLock(store, "test-lock")
    await lock.acquire()
    store.data.pop(lock.lock_key)

    await lock.release()  # must not raise
    assert store.deleted == []
