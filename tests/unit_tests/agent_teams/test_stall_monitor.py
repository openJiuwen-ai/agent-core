# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for GlobalStallMonitor and StallBudgetLedger."""

from __future__ import annotations

import copy
import dataclasses
import threading

import pytest

from openjiuwen.agent_teams.monitor.stall_monitor import (
    GlobalStallMonitor,
    MemberSnapshot,
    StallBudgetLedger,
)
from openjiuwen.agent_teams.schema.status import MemberStatus
from openjiuwen.agent_teams.tools.database.board_dao import BoardDao


def test_stall_monitor_never_interrupts_active_members():
    monitor = GlobalStallMonitor(mention_timeout_s=10.0)
    roster = [
        MemberSnapshot(name="coordinator", status=MemberStatus.READY, last_read_seq=1),
        MemberSnapshot(name="builder", status=MemberStatus.BUSY, last_read_seq=5),
    ]
    diag = monitor.evaluate(roster, board_head_seq=99)
    assert diag.stalled is False
    assert diag.reason == "active_workers"


def test_stall_monitor_detects_error_member_with_open_tasks():
    monitor = GlobalStallMonitor()
    roster = [
        MemberSnapshot(name="coordinator", status=MemberStatus.READY, last_read_seq=5),
        MemberSnapshot(name="worker-1", status=MemberStatus.ERROR, open_tasks=2),
    ]
    diag = monitor.evaluate(roster, board_head_seq=5)
    assert diag.stalled is True
    assert diag.reason == "crashed_with_tasks"
    assert diag.target_member == "coordinator"


def test_stall_monitor_detects_cyclic_wait():
    monitor = GlobalStallMonitor()
    roster = [
        MemberSnapshot(name="coordinator", status=MemberStatus.READY, last_read_seq=5),
        MemberSnapshot(name="a", status=MemberStatus.PAUSED, waiting_on="b"),
        MemberSnapshot(name="b", status=MemberStatus.PAUSED, waiting_on="a"),
    ]
    diag = monitor.evaluate(roster, board_head_seq=5)
    assert diag.stalled is True
    assert diag.reason == "cyclic_wait"
    assert diag.target_member == "coordinator"


@pytest.mark.parametrize(
    "target_status",
    [MemberStatus.ERROR, MemberStatus.STOPPED, MemberStatus.SHUTDOWN, None],
)
def test_stall_monitor_detects_dangling_wait_on_unavailable_or_absent_target(target_status):
    monitor = GlobalStallMonitor()
    roster = [
        MemberSnapshot(name="coordinator", status=MemberStatus.READY, last_read_seq=5),
        MemberSnapshot(name="worker-a", status=MemberStatus.PAUSED, waiting_on="worker-b"),
    ]
    if target_status is not None:
        roster.append(MemberSnapshot(name="worker-b", status=target_status, open_tasks=0))

    diag = monitor.evaluate(roster, board_head_seq=5)
    assert diag.stalled is True
    assert diag.reason == "dangling_wait"
    assert diag.target_member == "coordinator"
    assert "worker-b" in diag.detail


def test_stall_monitor_detects_unanswered_mention_and_handles_zero_timeout():
    monitor = GlobalStallMonitor(mention_timeout_s=0.0)
    idle_roster = [
        MemberSnapshot(name="coordinator", status=MemberStatus.READY, last_read_seq=3),
        MemberSnapshot(name="worker", status=MemberStatus.READY, unanswered_mention_age_s=0.0),
    ]
    assert monitor.evaluate(idle_roster, board_head_seq=3).stalled is False

    stale_roster = [
        MemberSnapshot(name="coordinator", status=MemberStatus.READY, last_read_seq=3),
        MemberSnapshot(name="worker", status=MemberStatus.DORMANT, unanswered_mention_age_s=0.5),
    ]
    diag = monitor.evaluate(stale_roster, board_head_seq=3)
    assert diag.stalled is True
    assert diag.reason == "unanswered_mention"
    assert diag.target_member == "worker"


def test_stall_monitor_evaluate_board_integrates_with_board_dao(tmp_path):
    dao = BoardDao(team_id="demo-team", jsonl_path=tmp_path / "board.jsonl")
    dao.post_sync("worker", "finished patch", channel="main")
    dao.advance_cursor("worker", dao.head_seq())

    monitor = GlobalStallMonitor()
    roster = [
        MemberSnapshot(name="coordinator", status=MemberStatus.READY),
        MemberSnapshot(name="worker", status=MemberStatus.PAUSED),
    ]
    diag = monitor.evaluate_board(roster, board_dao=dao)
    assert diag.stalled is True
    assert diag.reason == "unaddressed_result"
    assert diag.target_member == "coordinator"

    dao.advance_cursor("coordinator", dao.head_seq())
    settled = monitor.evaluate_board(roster, board_dao=dao)
    assert settled.stalled is False
    assert settled.reason == "ok"


def test_stall_budget_ledger_thread_safety_and_dataclass_interop():
    ledger = StallBudgetLedger(max_tokens=1000, max_requests=100, max_wall_seconds=60.0, started_at=100.0)
    threads = [
        threading.Thread(target=lambda: [ledger.record(tokens=5, requests=1) for _ in range(10)])
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert ledger.tokens_used == 200
    assert ledger.requests_used == 40
    assert ledger.can_continue(now=120.0) is True
    assert ledger.exceeded_reason(now=170.0) is not None

    as_dict = dataclasses.asdict(ledger)
    assert as_dict["tokens_used"] == 200
    cloned = copy.deepcopy(ledger)
    assert cloned == ledger
    cloned.record(tokens=900, requests=1)
    assert cloned.can_continue(now=120.0) is False
    assert ledger.tokens_used == 200
