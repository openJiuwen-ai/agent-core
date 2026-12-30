# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pending notes must survive concurrent writers: no whole-list overwrite races."""
import asyncio
import json

import pytest

from openjiuwen.harness.revert.store import RevertStore, owner_key


class _FakeKV:
    """In-memory BaseKVStore stand-in; sleeps force interleaving between steps."""

    def __init__(self) -> None:
        self._data: dict = {}

    async def get(self, key):
        await asyncio.sleep(0)
        return self._data.get(key)

    async def set(self, key, value):
        await asyncio.sleep(0)
        self._data[key] = value

    async def delete(self, key):
        await asyncio.sleep(0)
        self._data.pop(key, None)

    async def exists(self, key):
        return key in self._data

    async def exclusive_set(self, key, value):
        await asyncio.sleep(0)
        if key in self._data:
            return False
        self._data[key] = value
        return True

    async def get_by_prefix(self, prefix):
        await asyncio.sleep(0)
        return {key: value for key, value in self._data.items() if key.startswith(prefix)}

    async def delete_by_prefix(self, prefix):
        for key in [key for key in self._data if key.startswith(prefix)]:
            del self._data[key]


def _notes_key(session_id: str) -> str:
    return f"revert:{owner_key(session_id)}:session:{owner_key(session_id)}:notes"


@pytest.mark.asyncio
async def test_concurrent_add_notes_both_survive() -> None:
    store = RevertStore(_FakeKV())

    await asyncio.gather(store.add_note("s", "alpha"), store.add_note("s", "beta"))

    notes = await store.pending_notes("s")
    assert sorted(text for _nid, text in notes) == ["alpha", "beta"]


@pytest.mark.asyncio
async def test_concurrent_ack_and_add_keeps_the_new_note_without_the_acked_one() -> None:
    store = RevertStore(_FakeKV())
    await store.add_note("s", "doomed")
    notes = await store.pending_notes("s")
    acked_id = notes[0][0]

    await asyncio.gather(store.ack_notes("s", {acked_id}), store.add_note("s", "fresh"))

    texts = [text for _nid, text in await store.pending_notes("s")]
    assert texts == ["fresh"]


@pytest.mark.asyncio
async def test_notes_keep_insertion_order_and_ack_only_removes_acked_ids() -> None:
    store = RevertStore(_FakeKV())
    await store.add_note("s", "first")
    await store.add_note("s", "second")

    notes = await store.pending_notes("s")
    assert [text for _nid, text in notes] == ["first", "second"]

    await store.ack_notes("s", {notes[0][0]})
    assert [text for _nid, text in await store.pending_notes("s")] == ["second"]


@pytest.mark.asyncio
async def test_legacy_single_key_notes_still_read_and_ack() -> None:
    kv = _FakeKV()
    kv._data[_notes_key("s")] = json.dumps([{"id": "legacy-1", "text": "old"}], ensure_ascii=False)
    store = RevertStore(kv)

    notes = await store.pending_notes("s")
    assert notes == [("legacy-1", "old")]

    await store.ack_notes("s", {"legacy-1"})
    assert await store.pending_notes("s") == []


@pytest.mark.asyncio
async def test_legacy_notes_come_before_new_format_notes() -> None:
    kv = _FakeKV()
    kv._data[_notes_key("s")] = json.dumps([{"id": "legacy-1", "text": "old"}], ensure_ascii=False)
    store = RevertStore(kv)

    await store.add_note("s", "new")

    # Legacy notes are strictly older than anything written after the upgrade.
    assert [text for _nid, text in await store.pending_notes("s")] == ["old", "new"]
