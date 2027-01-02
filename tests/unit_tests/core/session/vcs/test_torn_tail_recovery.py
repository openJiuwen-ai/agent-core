#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for GitCode #2618 / GitHub #3512: torn WAL tail must be isolated."""

import pytest

from openjiuwen.core.session.vcs.jsonl_backend import JsonlBackend
from openjiuwen.core.session.vcs.models import LogEntry, StateDelta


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
