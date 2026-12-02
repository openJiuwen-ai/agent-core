# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for MentionDoorbell, GlobalStallMonitor, and BudgetLedger."""

from __future__ import annotations

import asyncio
import threading

import pytest

from openjiuwen.agent_teams.agent.coordination.doorbell import (
    MentionDoorbell,
    parse_mentions,
)
from openjiuwen.agent_teams.monitor.stall_monitor import (
    BudgetLedger,
    GlobalStallMonitor,
    MemberSnapshot,
)

pytestmark = pytest.mark.level0


class TestParseMentions:
    def test_extracts_member_channel_and_all_while_ignoring_emails(self):
        text = "Hi @fixer-1 and @#review, cc @all (contact dev@example.com, dup @fixer-1)"
        assert parse_mentions(text) == ["fixer-1", "#review", "all"]

    def test_empty_or_non_matching(self):
        assert parse_mentions("") == []
        assert parse_mentions("no mentions here user@host.org") == []


class TestMentionDoorbell:
    def test_passive_post_skips_mentions_only_and_wakes_all_mode(self):
        bell = MentionDoorbell()
        bell.register("fixer", wake_mode="mentions_only")
        bell.register("verifier", wake_mode="mentions_only", channels=("review",))
        bell.register("observer", wake_mode="all")

        woken = bell.notify(seq=1, sender="leader", content="Status: collecting done")
        assert woken == ["observer"]

    def test_targeted_channel_and_self_exclusion(self):
        bell = MentionDoorbell()
        bell.register("fixer", wake_mode="mentions_only")
        bell.register("verifier", wake_mode="mentions_only", channels=("review",))

        # Sender never wakes itself even if mentioning @all
        assert bell.notify(seq=1, sender="fixer", content="@all check @#review") == ["verifier"]
        assert bell.notify(seq=2, sender="verifier", content="@fixer please revise") == ["fixer"]

    def test_zero_poll_wait_and_missed_wakeup_protection(self):
        async def _run():
            bell = MentionDoorbell()
            bell.register("fixer", wake_mode="mentions_only")

            # Post arrives BEFORE fixer calls wait_for_mention -> must not sleep/miss
            bell.notify(seq=5, sender="leader", content="@fixer patch orders.py")
            assert await bell.wait_for_mention("fixer", since_seq=3, timeout=0.05) is True
            # Already caught up to seq=5 -> times out cleanly
            assert await bell.wait_for_mention("fixer", since_seq=5, timeout=0.02) is False

            # Concurrent wake while parked
            async def _delayed_notify():
                await asyncio.sleep(0.02)
                bell.notify(seq=6, sender="verifier", content="@fixer rework needed")

            task = asyncio.create_task(_delayed_notify())
            woke = await bell.wait_for_mention("fixer", since_seq=5, timeout=1.0)
            await task
            assert woke is True

        asyncio.run(_run())

    def test_unregister_wakes_parked_waiter_without_hanging(self):
        async def _run():
            bell = MentionDoorbell()
            bell.register(" fixer ", wake_mode="mentions_only", channels=("#review",))

            async def _unreg_later():
                await asyncio.sleep(0.02)
                bell.unregister("fixer")

            task = asyncio.create_task(_unreg_later())
            # timeout=None must NOT hang when unregistered while parked
            woke = await asyncio.wait_for(
                bell.wait_for_mention("fixer", since_seq=0, timeout=None),
                timeout=1.0,
            )
            await task
            assert woke is False

        asyncio.run(_run())

    def test_channel_hash_normalization(self):
        bell = MentionDoorbell()
        bell.register("verifier", wake_mode="mentions_only", channels=("#review",))
        assert bell.notify(seq=1, sender="fixer", content="Ready for @#review") == ["verifier"]

    def test_validation_errors(self):
        bell = MentionDoorbell()
        with pytest.raises(ValueError):
            bell.register("")
        with pytest.raises(ValueError):
            bell.register("a", wake_mode="invalid")  # type: ignore[arg-type]
        with pytest.raises(KeyError):
            bell.set_wake_mode("missing", "all")


class TestGlobalStallMonitor:
    def test_never_interrupts_when_any_worker_running(self):
        mon = GlobalStallMonitor(mention_timeout_s=10.0)
        roster = [
            MemberSnapshot("coordinator", "waiting", last_read_seq=1),
            MemberSnapshot("fixer", "running", open_tasks=1),
            MemberSnapshot("other", "crashed", open_tasks=2),
        ]
        diag = mon.evaluate(roster, board_head_seq=10)
        assert diag.stalled is False
        assert diag.reason == "active_workers"

    def test_detects_all_four_stall_modes(self):
        mon = GlobalStallMonitor(mention_timeout_s=15.0)

        # 1. Crashed member with open tasks
        d1 = mon.evaluate([MemberSnapshot("fixer", "crashed", open_tasks=1)], board_head_seq=3)
        assert d1.stalled and d1.reason == "crashed_with_tasks" and d1.target_member == "coordinator"

        # 2. Cyclic wait
        d2 = mon.evaluate(
            [
                MemberSnapshot("a", "waiting", waiting_on="b"),
                MemberSnapshot("b", "waiting", waiting_on="a"),
            ],
            board_head_seq=3,
        )
        assert d2.stalled and d2.reason == "cyclic_wait"

        # 3. Unanswered mention past threshold
        d3 = mon.evaluate(
            [MemberSnapshot("verifier", "waiting", unanswered_mention_age_s=20.0)],
            board_head_seq=3,
        )
        assert d3.stalled and d3.reason == "unanswered_mention" and d3.target_member == "verifier"

        # 4. Unaddressed result after coordinator's last_read_seq
        d4 = mon.evaluate(
            [MemberSnapshot("coordinator", "waiting", last_read_seq=2)],
            board_head_seq=5,
        )
        assert d4.stalled and d4.reason == "unaddressed_result" and d4.target_member == "coordinator"

        # Settled cleanly (including mention_timeout_s=0 with age=0.0 -> no false positive)
        d_ok = mon.evaluate(
            [MemberSnapshot("coordinator", "waiting", last_read_seq=5)],
            board_head_seq=5,
        )
        assert not d_ok.stalled and d_ok.reason == "ok"

        mon_zero = GlobalStallMonitor(mention_timeout_s=0.0)
        d_zero = mon_zero.evaluate(
            [MemberSnapshot("coordinator", "waiting", last_read_seq=5, unanswered_mention_age_s=0.0)],
            board_head_seq=5,
        )
        assert not d_zero.stalled and d_zero.reason == "ok"


class TestBudgetLedger:
    def test_thread_safe_caps(self):
        ledger = BudgetLedger(max_tokens=1000, max_requests=50, max_wall_seconds=10.0, started_at=100.0)
        threads = [
            threading.Thread(target=lambda: ledger.record(tokens=50, requests=1))
            for _ in range(10)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert ledger.tokens_used == 500
        assert ledger.requests_used == 10
        assert ledger.can_continue(now=105.0) is True
        assert "wall_timeout_exceeded" in (ledger.exceeded_reason(now=115.0) or "")
        ledger.record(tokens=600, requests=1)
        assert "token_budget_exceeded" in (ledger.exceeded_reason(now=105.0) or "")
