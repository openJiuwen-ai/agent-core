# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for UserMemStore corrupt-payload handling (issue #2777 follow-up
to #2740): a single corrupt record must not break listing, reading, or
silently overwrite/delete data on update/delete paths."""

import json

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.store.kv.in_memory_kv_store import InMemoryKVStore
from openjiuwen.core.memory.manage.mem_model.user_mem_store import UserMemStore

_UID = "u1"
_SID = "s1"


def _make(n: int) -> str:
    """24-char zero-padded id (matches DataIdManager format)."""
    return f"{n:024d}"


def _doc(mem_id: str, text: str) -> dict:
    return {"id": mem_id, "mem": text, "mem_type": "USER_PROFILE", "timestamp": 1700000000}


@pytest.fixture
def store():
    return UserMemStore(InMemoryKVStore())


@pytest.mark.asyncio
async def test_write_get_update_delete_roundtrip(store):
    mid = _make(1)
    await store.write(_UID, _SID, mid, _doc(mid, "hello"))
    assert (await store.get(_UID, _SID, mid))["mem"] == "hello"

    await store.update(_UID, _SID, mid, {"mem": "changed"})
    assert (await store.get(_UID, _SID, mid))["mem"] == "changed"

    await store.delete(_UID, _SID, mid)
    assert await store.get(_UID, _SID, mid) is None


@pytest.mark.asyncio
async def test_batch_get_skips_corrupt_payload(store):
    """One corrupt record must not break the whole listing: readable ones
    survive, the corrupt one is skipped (list_memories semantics)."""
    await store.write(_UID, _SID, _make(1), _doc("m1", "good-1"))
    await store.write(_UID, _SID, _make(2), _doc("m2", "good-2"))
    # Corrupt the payload of a third id behind the store's back.
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, _make(3)), "{not-json")

    result = await store.batch_get(_UID, _SID, [_make(1), _make(2), _make(3)])
    assert [r["mem"] for r in result] == ["good-1", "good-2"]


@pytest.mark.asyncio
async def test_batch_get_all_corrupt_returns_empty(store):
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, _make(1)), "{not-json")
    assert await store.batch_get(_UID, _SID, [_make(1)]) == []


@pytest.mark.asyncio
async def test_get_corrupt_payload_returns_none(store):
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"), "{not-json")
    assert await store.get(_UID, _SID, "bad") is None


@pytest.mark.asyncio
async def test_update_corrupt_payload_raises_and_preserves(store):
    """update must refuse to merge into an unreadable record and keep the
    original bytes for repair (SimpleMemoryIndex update semantics)."""
    corrupt = "{not-json"
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"), corrupt)

    with pytest.raises(BaseError):
        await store.update(_UID, _SID, "bad", {"mem": "evil"})

    raw = await store.kv_store.get(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"))
    assert raw == corrupt


@pytest.mark.asyncio
async def test_delete_corrupt_payload_raises_and_preserves(store):
    """delete must stay atomic: a corrupt record is refused instead of
    half-cleaning the ids index and losing the original bytes."""
    corrupt = json.dumps({"id": "bad", "mem": "x"})[:-3] + "xxx"  # broken JSON
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"), corrupt)

    with pytest.raises(BaseError):
        await store.delete(_UID, _SID, "bad")

    raw = await store.kv_store.get(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"))
    assert raw == corrupt


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["null", "[]", "123", '"just a string"'])
async def test_update_non_dict_payload_raises_and_preserves(store, payload):
    """A syntactically valid but non-object payload must be refused like a
    corrupt one instead of crashing with a bare TypeError from the merge
    assignment (update merges only into JSON objects)."""
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"), payload)

    with pytest.raises(BaseError):
        await store.update(_UID, _SID, "bad", {"mem": "evil"})

    raw = await store.kv_store.get(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"))
    assert raw == payload


@pytest.mark.asyncio
async def test_update_non_utf8_bytes_payload_raises_and_preserves(store):
    """json.loads(bytes) raises UnicodeDecodeError (a ValueError, not a
    JSONDecodeError) on non-UTF-8 input: it must map to the corrupt-payload
    error instead of escaping the handler."""
    corrupt = b"\xff\xfe{not-utf8"
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"), corrupt)

    with pytest.raises(BaseError):
        await store.update(_UID, _SID, "bad", {"mem": "evil"})

    raw = await store.kv_store.get(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"))
    assert raw == corrupt


@pytest.mark.asyncio
async def test_batch_get_skips_non_utf8_bytes_payload(store):
    """A non-UTF-8 bytes payload is corrupt for batch_get: skip it and keep
    the readable records instead of failing the whole listing."""
    await store.write(_UID, _SID, _make(1), _doc("m1", "good-1"))
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, _make(2)), b"\xff\xfe{not-utf8")

    result = await store.batch_get(_UID, _SID, [_make(1), _make(2)])
    assert [r["mem"] for r in result] == ["good-1"]


@pytest.mark.asyncio
async def test_get_non_utf8_bytes_payload_returns_none(store):
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"), b"\xff\xfe{not-utf8")
    assert await store.get(_UID, _SID, "bad") is None


@pytest.mark.asyncio
async def test_delete_non_utf8_bytes_payload_raises_and_preserves(store):
    """delete must stay atomic for non-UTF-8 bytes payloads too."""
    corrupt = b"\xff\xfe{not-utf8"
    await store.kv_store.set(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"), corrupt)

    with pytest.raises(BaseError):
        await store.delete(_UID, _SID, "bad")

    raw = await store.kv_store.get(store._UserMemStore__get_user_mem_key(_UID, _SID, "bad"))
    assert raw == corrupt
