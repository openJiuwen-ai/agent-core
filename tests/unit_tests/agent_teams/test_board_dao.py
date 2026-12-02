# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for monotonic-seq BoardDao with atomic JSONL append & cursor replay."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest


def _load_board_dao_module():
    mod_path = (
        Path(__file__).resolve().parents[3]
        / "openjiuwen"
        / "agent_teams"
        / "tools"
        / "database"
        / "board_dao.py"
    )
    spec = importlib.util.spec_from_file_location("openjiuwen_board_dao_test", mod_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


board_dao_mod = _load_board_dao_module()
BoardBudgetExceededError = board_dao_mod.BoardBudgetExceededError
BoardDao = board_dao_mod.BoardDao
BoardMessage = board_dao_mod.BoardMessage
extract_ref_seqs = board_dao_mod.extract_ref_seqs


def test_extract_ref_seqs_edge_cases() -> None:
    assert extract_ref_seqs("") == ()
    assert extract_ref_seqs("check #1, #12 and #1 again; ignore #0 and foo#99") == (1, 12)
    assert extract_ref_seqs("(#4) -> #7") == (4, 7)


def test_concurrent_monotonic_seq_and_jsonl_hydration(tmp_path: Path) -> None:
    jsonl = tmp_path / "team data" / "board.jsonl"

    async def _run() -> list[BoardMessage]:
        dao = BoardDao("team-alpha", jsonl_path=jsonl)
        tasks = [
            dao.post(
                f"worker-{i % 4}",
                f"update #{i} from worker-{i % 4}",
                mentions=["verifier"] if i % 2 == 0 else [],
                metadata={"idx": i},
            )
            for i in range(1, 51)
        ]
        return await asyncio.gather(*tasks)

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


def test_crash_safe_hydration_skips_truncated_trailing_line(tmp_path: Path) -> None:
    jsonl = tmp_path / "crash_board.jsonl"
    dao = BoardDao("team-crash", jsonl_path=jsonl)
    m1 = dao.post_sync("leader", "blueprint ready", message_type="blueprint")
    m2 = dao.post_sync("fixer", "patch ready for #1", message_type="candidate")
    assert (m1.seq, m2.seq) == (1, 2)

    # Simulate interrupted write leaving a truncated JSON line at EOF.
    with jsonl.open("a", encoding="utf-8") as fh:
        fh.write('{"team_id":"team-crash","seq":3,"agent_name":"verif')

    recovered = BoardDao("team-crash", jsonl_path=jsonl)
    assert recovered.head_seq() == 2
    assert recovered.message_count() == 2
    assert recovered.corrupt_lines_skipped == 1

    # Next post continues cleanly at seq=3.
    m3 = recovered.post_sync("verifier", "verified #2", message_type="verdict")
    assert m3.seq == 3
    assert m3.ref_seqs == (2,)


def test_cursor_replay_channels_and_targeted_seqs(tmp_path: Path) -> None:
    dao = BoardDao("team-cursor", jsonl_path=tmp_path / "c.jsonl")
    dao.post_sync("leader", "goal", channel="main", message_type="blueprint")
    dao.post_sync("ui", "css fix", channel="frontend", message_type="post")
    dao.post_sync("fixer", "diff for #1", channel="main", message_type="candidate")
    dao.post_sync("verifier", "pass #3", channel="main", message_type="verdict")

    assert dao.get_cursor("reviewer") == 0
    assert dao.unread_count("reviewer", channel="main") == 3

    batch1 = dao.read_board(since=0, channel="main", limit=2, member_name="reviewer")
    assert [m.seq for m in batch1] == [1, 3]
    assert dao.get_cursor("reviewer") == 3
    assert dao.unread_count("reviewer", channel="main") == 1

    batch2 = dao.read_board(
        since=dao.get_cursor("reviewer"), channel="main", limit=10, member_name="reviewer"
    )
    assert [m.seq for m in batch2] == [4]
    assert dao.get_cursor("reviewer") == 4
    assert dao.unread_count("reviewer", channel="main") == 0

    # Targeted #seq lookup ignores cursor and returns exact requested records.
    targeted = dao.read_board(seqs=[2, 4])
    assert [m.seq for m in targeted] == [2, 4]

    # Filter by message_type.
    verdicts = dao.read_board(since=0, message_type="verdict")
    assert [m.seq for m in verdicts] == [4]


def test_budget_cap_and_content_truncation() -> None:
    dao = BoardDao("team-cap", max_messages=2, max_content_chars=24)
    m1 = dao.post_sync("a", "x" * 100, mentions=["*", "verifier", "verifier"])
    assert len(m1.content) <= 24
    assert m1.content.endswith("...")
    assert m1.mentions == ("all", "verifier")

    dao.post_sync("b", "second")
    with pytest.raises(BoardBudgetExceededError):
        dao.post_sync("c", "third exceeds cap")
