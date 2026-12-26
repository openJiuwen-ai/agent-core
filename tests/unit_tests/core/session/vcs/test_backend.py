# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Backend CRUD + truncate tests, parametrized across jsonl and kv backends."""
import pytest

from openjiuwen.core.foundation.store.kv.in_memory_kv_store import InMemoryKVStore
from openjiuwen.core.session.vcs.jsonl_backend import JsonlBackend
from openjiuwen.core.session.vcs.kv_backend import KvBackend
from openjiuwen.core.session.vcs.models import (
    Commit,
    Head,
    LogEntry,
    MessageDelta,
    Snapshot,
    StateDelta,
)


def _backend(kind, tmp_path):
    if kind == "jsonl":
        return JsonlBackend("sess-1", tmp_path)
    return KvBackend("sess-1", InMemoryKVStore())


def _entry(event_id, text="x"):
    return LogEntry(
        event_id=event_id,
        context=[MessageDelta(context_id="c1", kind="append", messages=[{"role": "user", "content": text}])],
        state=StateDelta(set={"k": event_id}),
        ts=1.0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["jsonl", "kv"])
async def test_append_read_roundtrip(kind, tmp_path):
    backend = _backend(kind, tmp_path)
    await backend.append_log(_entry(1, "a"))
    await backend.append_log(_entry(2, "b"))
    entries = await backend.read_log()
    assert [e.event_id for e in entries] == [1, 2]
    assert entries[0].context[0].messages[0]["content"] == "a"
    assert entries[1].state.set == {"k": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["jsonl", "kv"])
async def test_read_since(kind, tmp_path):
    backend = _backend(kind, tmp_path)
    for i in range(1, 6):
        await backend.append_log(_entry(i))
    entries = await backend.read_log(since_event_id=3)
    assert [e.event_id for e in entries] == [4, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["jsonl", "kv"])
async def test_snapshot_put_get_latest(kind, tmp_path):
    backend = _backend(kind, tmp_path)
    await backend.put_snapshot(Snapshot(snapshot_id="s1", event_id_high=2, state={"v": 1}))
    await backend.put_snapshot(Snapshot(snapshot_id="s2", event_id_high=5, state={"v": 2}))
    assert (await backend.get_snapshot("s1")).event_id_high == 2
    assert (await backend.latest_snapshot()).snapshot_id == "s2"
    assert (await backend.latest_snapshot(at_event_id=3)).snapshot_id == "s1"
    assert await backend.get_snapshot("nope") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["jsonl", "kv"])
async def test_commit_put_get_list(kind, tmp_path):
    backend = _backend(kind, tmp_path)
    await backend.put_commit(Commit(commit_id="c1", event_id_high=1))
    await backend.put_commit(Commit(commit_id="c2", parent_id="c1", event_id_high=3))
    assert (await backend.get_commit("c2")).parent_id == "c1"
    assert {c.commit_id for c in await backend.list_commits()} == {"c1", "c2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["jsonl", "kv"])
async def test_head_put_get_overwrite(kind, tmp_path):
    backend = _backend(kind, tmp_path)
    assert await backend.get_head() is None
    await backend.put_head(Head(event_id=7, commit_id="c1"))
    assert (await backend.get_head()).event_id == 7
    await backend.put_head(Head(event_id=9, commit_id="c2", forked_from=("src", "c0")))
    head = await backend.get_head()
    assert head.event_id == 9
    assert head.forked_from == ("src", "c0")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["jsonl", "kv"])
async def test_truncate_drops_after(kind, tmp_path):
    backend = _backend(kind, tmp_path)
    for i in range(1, 6):
        await backend.append_log(_entry(i))
    await backend.put_snapshot(Snapshot(snapshot_id="s_low", event_id_high=2))
    await backend.put_snapshot(Snapshot(snapshot_id="s_high", event_id_high=4))
    await backend.put_commit(Commit(commit_id="c_low", event_id_high=2))
    await backend.put_commit(Commit(commit_id="c_high", event_id_high=4))
    await backend.truncate(after_event_id=2)
    assert [e.event_id for e in await backend.read_log()] == [1, 2]
    assert await backend.get_snapshot("s_low") is not None
    assert await backend.get_snapshot("s_high") is None
    assert {c.commit_id for c in await backend.list_commits()} == {"c_low"}

@pytest.mark.asyncio
async def test_jsonl_append_recovers_after_torn_tail(tmp_path):
    """A torn write (partial line, no newline) must not poison later appends.

    Regression for _append_line appending after an unterminated trailing
    line, which glued new events onto the corrupt line and made _read_log
    drop every event after it.
    """
    backend = _backend("jsonl", tmp_path)
    await backend.append_log(_entry(1))
    # Simulate a crash mid-append: a partial line without a trailing newline.
    with open(backend._log_path, "a", encoding="utf-8") as handle:
        handle.write('{"event_id": 3, "kind": "stat')
    # Later events must stay readable after the torn tail is isolated.
    await backend.append_log(_entry(4))
    await backend.append_log(_entry(5))
    entries = await backend.read_log()
    assert [e.event_id for e in entries] == [1, 4, 5]

@pytest.mark.asyncio
async def test_jsonl_truncate_keeps_events_after_corrupt_line(tmp_path):
    """Truncate must share the read recovery semantics: a corrupt line is
    skipped, not a stop boundary, otherwise rewind would permanently drop
    valid events that sit after a torn tail (regression)."""
    backend = _backend("jsonl", tmp_path)
    await backend.append_log(_entry(1))
    # Simulate a crash mid-append: a partial line without a trailing newline.
    with open(backend._log_path, "a", encoding="utf-8") as handle:
        handle.write('{"event_id": 3, "kind": "stat')
    await backend.append_log(_entry(4))
    await backend.append_log(_entry(5))

    await backend.truncate(after_event_id=5)

    entries = await backend.read_log()
    assert [e.event_id for e in entries] == [1, 4, 5]

@pytest.mark.asyncio
async def test_jsonl_read_skips_torn_multibyte_tail(tmp_path):
    """A torn write that cuts a multi-byte UTF-8 character in half must not
    raise UnicodeDecodeError out of the read: the undecodable line is
    skipped like any other corrupt record and later events stay readable."""
    backend = _backend("jsonl", tmp_path)
    await backend.append_log(_entry(1, "中文内容"))
    # Simulate a crash mid-append that cuts a multi-byte character in half.
    with open(backend._log_path, "ab") as handle:
        handle.write('{"中'.encode("utf-8")[:-1])
    await backend.append_log(_entry(4))
    await backend.append_log(_entry(5))
    entries = await backend.read_log()
    assert [e.event_id for e in entries] == [1, 4, 5]

@pytest.mark.asyncio
async def test_jsonl_truncate_skips_undecodable_lines(tmp_path):
    """Undecodable bytes (torn multi-byte tail) share the corrupt-line skip
    semantics in both read and truncate: later valid events survive the
    rewrite instead of being physically dropped."""
    backend = _backend("jsonl", tmp_path)
    await backend.append_log(_entry(1))
    # An undecodable line in the middle of the file.
    with open(backend._log_path, "ab") as handle:
        handle.write(b"\xff\xfe\xff\n")
    await backend.append_log(_entry(4))
    # A torn trailing line that cuts a multi-byte character in half.
    with open(backend._log_path, "ab") as handle:
        handle.write('{"中'.encode("utf-8")[:-1])
    await backend.append_log(_entry(5))

    await backend.truncate(after_event_id=5)

    entries = await backend.read_log()
    assert [e.event_id for e in entries] == [1, 4, 5]
