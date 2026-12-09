# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for monotonic-seq BoardDao with crash-safe JSONL append & cursor replay."""

from __future__ import annotations

import asyncio
import errno
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from openjiuwen.agent_teams.tools.database.board_dao import (
    BoardBudgetExceededError,
    BoardDao,
    BoardMessage,
    extract_ref_seqs,
)

pytestmark = pytest.mark.level0


def test_extract_ref_seqs_edge_cases() -> None:
    assert extract_ref_seqs("") == ()
    assert extract_ref_seqs("check #1, #12 and #1 again; ignore #0 and foo#99") == (1, 12)
    assert extract_ref_seqs("(#4) -> #7") == (4, 7)


def test_concurrent_async_and_threaded_monotonic_seq_and_hydration(tmp_path: Path) -> None:
    jsonl = tmp_path / "team data" / "board.jsonl"
    dao = BoardDao("team-alpha", jsonl_path=jsonl)

    # Real multi-threaded contention alongside async writers.
    def _thread_worker(idx: int) -> BoardMessage:
        return dao.post_sync(f"thread-{idx % 4}", f"thread msg #{idx}", metadata={"src": "thread"})

    async def _run() -> list[BoardMessage]:
        with ThreadPoolExecutor(max_workers=6) as pool:
            thread_futs = [pool.submit(_thread_worker, i) for i in range(1, 26)]
            async_tasks = [
                dao.post(
                    f"async-{i % 4}",
                    f"async update #{i}",
                    mentions=["verifier"] if i % 2 == 0 else [],
                    metadata={"src": "async"},
                )
                for i in range(26, 51)
            ]
            async_res = await asyncio.gather(*async_tasks)
            thread_res = [f.result() for f in thread_futs]
        return list(thread_res) + list(async_res)

    posted = asyncio.run(_run())
    seqs = sorted(m.seq for m in posted)
    assert seqs == list(range(1, 51))
    assert jsonl.is_file()

    # Re-hydrate from disk into a fresh BoardDao instance.
    reloaded = BoardDao("team-alpha", jsonl_path=jsonl)
    assert reloaded.head_seq() == 50
    assert reloaded.message_count() == 50
    assert reloaded.corrupt_lines_skipped == 0
    first_five = reloaded.read_board(since=0, limit=5)
    assert [m.seq for m in first_five] == [1, 2, 3, 4, 5]


def test_crash_safe_hydration_and_subsequent_append_survives_restart(tmp_path: Path) -> None:
    jsonl = tmp_path / "crash_board.jsonl"
    dao = BoardDao("team-crash", jsonl_path=jsonl)
    m1 = dao.post_sync("leader", "blueprint ready", message_type="blueprint")
    m2 = dao.post_sync("fixer", "patch ready for #1", message_type="candidate")
    assert (m1.seq, m2.seq) == (1, 2)

    # Simulate interrupted write leaving a truncated JSON line without trailing newline at EOF.
    with jsonl.open("a", encoding="utf-8") as fh:
        fh.write('{"team_id":"team-crash","seq":3,"agent_name":"verif')

    recovered = BoardDao("team-crash", jsonl_path=jsonl)
    assert recovered.head_seq() == 2
    assert recovered.message_count() == 2
    assert recovered.corrupt_lines_skipped == 1

    # Next post must start on a fresh physical line (never glued onto the truncated fragment).
    m3 = recovered.post_sync("verifier", "verified #2", message_type="verdict")
    assert m3.seq == 3
    assert m3.ref_seqs == (2,)

    # Re-hydrate a third time from disk to verify seq=3 is durably preserved.
    reloaded_again = BoardDao("team-crash", jsonl_path=jsonl)
    assert reloaded_again.head_seq() == 3
    assert [m.seq for m in reloaded_again.read_board(since=0, limit=10)] == [1, 2, 3]
    assert reloaded_again.corrupt_lines_skipped == 1


def test_cursor_replay_never_skips_unread_on_seqs_or_filtered_reads(tmp_path: Path) -> None:
    dao = BoardDao("team-cursor", jsonl_path=tmp_path / "c.jsonl")
    dao.post_sync("leader", "goal", channel="main", message_type="blueprint")
    dao.post_sync("ui", "css fix", channel="frontend", message_type="post")
    dao.post_sync("fixer", "diff for #1", channel="main", message_type="candidate")
    dao.post_sync("verifier", "pass #3", channel="main", message_type="verdict")

    assert dao.get_cursor("reviewer") == 0
    assert dao.unread_count("reviewer") == 4

    # Targeted seqs lookup MUST NOT advance global cursor.
    targeted = dao.read_board(seqs=[2, 4], member_name="reviewer")
    assert [m.seq for m in targeted] == [2, 4]
    assert dao.get_cursor("reviewer") == 0

    # Channel-filtered read MUST NOT advance global cursor over seq=2 (frontend).
    main_only = dao.read_board(since=0, channel="main", limit=2, member_name="reviewer")
    assert [m.seq for m in main_only] == [1, 3]
    assert dao.get_cursor("reviewer") == 0
    assert dao.unread_count("reviewer") == 4

    # Message-type-filtered read MUST NOT advance global cursor.
    verdicts = dao.read_board(since=0, message_type="verdict", member_name="reviewer")
    assert [m.seq for m in verdicts] == [4]
    assert dao.get_cursor("reviewer") == 0

    # Unfiltered delta reads DO advance global cursor loss-free.
    batch1 = dao.read_board(since=0, limit=2, member_name="reviewer")
    assert [m.seq for m in batch1] == [1, 2]
    assert dao.get_cursor("reviewer") == 2
    assert dao.unread_count("reviewer") == 2

    batch2 = dao.read_board(since=dao.get_cursor("reviewer"), limit=10, member_name="reviewer")
    assert [m.seq for m in batch2] == [3, 4]
    assert dao.get_cursor("reviewer") == 4
    assert dao.unread_count("reviewer") == 0


def test_fsync_io_error_is_logged_and_propagated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jsonl = tmp_path / "fsync_fail.jsonl"
    dao = BoardDao("team-fsync", jsonl_path=jsonl)

    def _boom(_fd: int) -> None:
        raise OSError(errno.EIO, "simulated disk I/O error")

    monkeypatch.setattr(os, "fsync", _boom)
    with pytest.raises(OSError):
        dao.post_sync("leader", "should not silently succeed")
    # Failed commit must not pollute in-memory sequence state.
    assert dao.head_seq() == 0
    assert dao.message_count() == 0


def test_failed_fsync_rolls_back_append_so_retry_keeps_its_seq(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jsonl = tmp_path / "fsync_retry.jsonl"
    dao = BoardDao("team-fsync-retry", jsonl_path=jsonl)
    dao.post_sync("leader", "first")
    size_before = jsonl.stat().st_size

    real_fsync = os.fsync
    calls = {"n": 0}

    def _fail_once(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.EIO, "simulated disk I/O error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _fail_once)
    with pytest.raises(OSError):
        dao.post_sync("leader", "lost write")
    # The bytes of the failed append must not stay in the file.
    assert jsonl.stat().st_size == size_before

    retried = dao.post_sync("leader", "retried write")
    assert retried.seq == 2

    reloaded = BoardDao("team-fsync-retry", jsonl_path=jsonl)
    assert reloaded.corrupt_lines_skipped == 0
    assert [(m.seq, m.content) for m in reloaded.read_board(since=0, limit=10)] == [
        (1, "first"),
        (2, "retried write"),
    ]


def test_budget_cap_and_content_truncation() -> None:
    dao = BoardDao("team-cap", max_messages=2, max_content_chars=24)
    m1 = dao.post_sync("a", "x" * 100, mentions=["*", "verifier", "verifier"])
    assert len(m1.content) <= 24
    assert m1.content.endswith("...")
    assert m1.mentions == ("all", "verifier")

    dao.post_sync("b", "second")
    with pytest.raises(BoardBudgetExceededError):
        dao.post_sync("c", "third exceeds cap")
