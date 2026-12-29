#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for GitCode #2618 / GitHub #3512: torn WAL tail must be isolated."""

import pytest

from openjiuwen.core.session.vcs.backend import encode_log_entry
from openjiuwen.core.session.vcs.jsonl_backend import JsonlBackend
from openjiuwen.core.session.vcs.models import Head, LogEntry, StateDelta


def _entry(event_id):
    return LogEntry(event_id=event_id, state=StateDelta(set={"k": event_id}), ts=1.0)


@pytest.mark.asyncio
async def test_append_after_torn_tail_keeps_new_events_readable(tmp_path):
    """A torn tail followed by append must not corrupt subsequent events."""
    backend = JsonlBackend("sess", tmp_path)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write('{"event_id": 3, "ts": 1.0, "crc": 99999, ')  # torn, no newline

    await backend.append_log(_entry(4))
    await backend.append_log(_entry(5))

    raw = log_path.read_text(encoding="utf-8")
    assert raw.count("\n") == 4  # 1, 2, 4, 5 each on its own line
    assert [e.event_id for e in await backend.read_log()] == [1, 2, 4, 5]


@pytest.mark.asyncio
async def test_append_after_torn_tail_on_empty_log(tmp_path):
    """A log containing only a torn tail recovers on the next append."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text('{"event_id": 1, "ts": 1.0, ', encoding="utf-8")

    await backend.append_log(_entry(2))
    assert [e.event_id for e in await backend.read_log()] == [2]


@pytest.mark.asyncio
async def test_append_after_large_torn_tail_crosses_chunk_boundary(tmp_path):
    """A torn tail larger than the 8KiB backward-scan chunk is still discarded."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(b"x" * 20000 + b'{"torn": ')

    await backend.append_log(_entry(7))
    assert [e.event_id for e in await backend.read_log()] == [7]


@pytest.mark.asyncio
async def test_complete_record_missing_only_newline_is_kept(tmp_path):
    """A complete valid record whose trailing newline was lost must not be deleted."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    complete = encode_log_entry(_entry(1))
    log_path.write_text(complete, encoding="utf-8")  # no trailing newline
    await backend.put_head(Head(event_id=1, commit_id=None, forked_from=None))

    await backend.append_log(_entry(2))
    assert [e.event_id for e in await backend.read_log()] == [1, 2]


@pytest.mark.asyncio
async def test_huge_torn_tail_preserves_prior_complete_events(tmp_path):
    """A torn tail above the bounded scan limit must not truncate the whole WAL."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    prior = b"".join(encode_log_entry(_entry(i)).encode("utf-8") + b"\n" for i in range(1, 6))
    log_path.write_bytes(prior + b"x" * (1024 * 1024 + 100) + b'{"torn": ')

    await backend.append_log(_entry(6))
    assert [e.event_id for e in await backend.read_log()] == [1, 2, 3, 4, 5, 6]


@pytest.mark.asyncio
async def test_uncommitted_complete_tail_is_truncated_not_rescued(tmp_path):
    """A complete record with event_id > HEAD is a crash leftover and must not be rescued."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stale = LogEntry(event_id=2, state=StateDelta(set={"k": "STALE"}), ts=1.0)
    log_path.write_bytes(
        encode_log_entry(_entry(1)).encode("utf-8") + b"\n"
        + encode_log_entry(stale).encode("utf-8")  # HEAD is still 1
    )
    await backend.put_head(Head(event_id=1, commit_id=None, forked_from=None))

    await backend.append_log(_entry(2))
    # The uncommitted tail must have been truncated, so the file has exactly
    # two newline-terminated records and event 2 carries the new state.
    assert log_path.read_bytes().count(b"\n") == 2
    entries = await backend.read_log()
    assert [e.event_id for e in entries] == [1, 2]
    assert entries[1].state.set == {"k": 2}


@pytest.mark.asyncio
async def test_unreadable_head_does_not_block_append(tmp_path):
    """A corrupt HEAD must not permanently prevent WAL recovery and appends."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(encode_log_entry(_entry(1)).encode("utf-8") + b"\n" + b'{"torn": ')
    (tmp_path / "sess" / "HEAD").write_text("{not valid json", encoding="utf-8")

    await backend.append_log(_entry(2))
    assert [e.event_id for e in await backend.read_log()] == [1, 2]
    with pytest.raises(ValueError):
        await backend.get_head()  # strict: None would be mistaken for a new session


@pytest.mark.asyncio
async def test_truncate_stops_at_first_entry_beyond_after_event_id(tmp_path):
    """_truncate must mirror replay break semantics, never revive stale tail deltas."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        encode_log_entry(_entry(1)),
        encode_log_entry(_entry(2)),
        encode_log_entry(_entry(4)),
        encode_log_entry(_entry(3)),
    ]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    await backend.put_head(Head(event_id=2, commit_id=None, forked_from=None))
    await backend.truncate(after_event_id=3)
    # Replay applies 1,2 and breaks at event 4 (>3); truncate stops there so
    # the out-of-order stale event 3 cannot resurrect on later replay.
    assert log_path.read_text(encoding="utf-8").splitlines() == lines[:2]


@pytest.mark.asyncio
async def test_corrupt_head_never_rescues_uncommitted_complete_tail(tmp_path):
    """With a corrupt HEAD, even a complete tail record without newline is discarded."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(encode_log_entry(_entry(1)).encode("utf-8") + b"\n"
                         + encode_log_entry(_entry(2)).encode("utf-8"))  # complete, no \n
    (tmp_path / "sess" / "HEAD").write_text("{corrupt", encoding="utf-8")
    await backend.append_log(_entry(3))
    assert [e.event_id for e in await backend.read_log()] == [1, 3]


@pytest.mark.asyncio
async def test_torn_tail_with_invalid_utf8_does_not_raise(tmp_path):
    """A torn multi-byte UTF-8 tail must stop replay cleanly, not raise UnicodeDecodeError."""
    backend = JsonlBackend("sess", tmp_path)
    log_path = tmp_path / "sess" / "logs" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(
        encode_log_entry(_entry(1)).encode("utf-8") + b"\n"
        + "中文截断".encode("utf-8")[:5]  # torn multi-byte tail, no newline
    )

    assert [e.event_id for e in await backend.read_log()] == [1]
    await backend.append_log(_entry(2))
    assert [e.event_id for e in await backend.read_log()] == [1, 2]


