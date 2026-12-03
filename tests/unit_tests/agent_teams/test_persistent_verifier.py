# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for mode-agnostic PersistentVerifierLoop & DeterministicCandidateArbitrator."""

from __future__ import annotations

import asyncio

import pytest

from openjiuwen.agent_teams.agent.scheduling.persistent_verifier import (
    CandidateArtifact,
    DeterministicCandidateArbitrator,
    PersistentVerifierLoop,
)

pytestmark = pytest.mark.level0


def test_persistent_multi_round_peer_rejection_then_pass() -> None:
    loop = PersistentVerifierLoop(max_rounds=2, coordinator_name="coordinator")

    # Round 1: both candidates fail -> routes directly to @author (not coordinator).
    r1 = loop.evaluate_round(
        [
            CandidateArtifact(
                candidate_id="r1-min",
                author="minimal-fixer",
                round_index=1,
                diff_lines=4,
                business_status="pass",
                security_status="fail",
                cleanup_passed=True,
                target_unchanged=True,
                failure_detail="extract_single_member still vulnerable",
                seq=2,
            ),
            CandidateArtifact(
                candidate_id="r1-def",
                author="defense-fixer",
                round_index=1,
                diff_lines=12,
                business_status="fail",
                security_status="pass",
                cleanup_passed=True,
                target_unchanged=True,
                failure_detail="broke test_nested_extract",
                seq=3,
            ),
        ]
    )
    assert r1.verdict == "reject_rework"
    assert r1.round_index == 1
    assert r1.next_recipient == "minimal-fixer"
    assert r1.winner_id is None
    assert "extract_single_member still vulnerable" in r1.feedback

    # History is retained across rounds for incremental author feedback.
    min_fb = loop.get_author_feedback("minimal-fixer")
    assert len(min_fb) == 1
    assert "extract_single_member" in min_fb[0]

    # Round 2: minimal-fixer fixes remaining site -> passes & routes to coordinator.
    r2 = loop.evaluate_round(
        [
            CandidateArtifact(
                candidate_id="r2-min",
                author="minimal-fixer",
                round_index=2,
                diff_lines=6,
                business_status="pass",
                security_status="pass",
                cleanup_passed=True,
                target_unchanged=True,
                dynamic_verified=True,
                seq=5,
            )
        ]
    )
    assert r2.verdict == "pass"
    assert r2.round_index == 2
    assert r2.next_recipient == "coordinator"
    assert r2.winner_id == "r2-min"
    assert len(loop.history) == 3
    assert len(loop.round_decisions) == 2


def test_internal_round_counter_enforces_max_rounds_even_with_stale_candidate_round_index() -> None:
    loop = PersistentVerifierLoop(max_rounds=2, coordinator_name="lead")
    # Caller mistakenly passes round_index=1 on both rounds; loop must still escalate on round 2.
    r1 = loop.evaluate_round(
        [
            CandidateArtifact(
                candidate_id="r1-c1",
                author="fixer-a",
                round_index=1,
                diff_lines=5,
                business_status="fail",
                security_status="pass",
                cleanup_passed=True,
                target_unchanged=True,
                failure_detail="unit test regression",
            )
        ]
    )
    assert r1.verdict == "reject_rework"
    assert r1.round_index == 1

    r2 = loop.evaluate_round(
        [
            CandidateArtifact(
                candidate_id="r2-c1",
                author="fixer-a",
                round_index=1,  # stale caller round_index!
                diff_lines=7,
                business_status="pass",
                security_status="fail",
                cleanup_passed=True,
                target_unchanged=True,
                failure_detail="PoC still triggers",
            )
        ]
    )
    assert r2.verdict == "escalate_exhausted"
    assert r2.round_index == 2
    assert r2.next_recipient == "lead"
    assert r2.winner_id is None
    assert "Max rounds (2) exhausted" in r2.feedback


def test_deterministic_arbitration_priority_tie_breakers_and_accurate_passing_count() -> None:
    arb = DeterministicCandidateArbitrator(max_selected=3, preferred_authors=("minimal-fixer",))
    loop = PersistentVerifierLoop(max_rounds=2, arbitrator=arb)

    cands = [
        CandidateArtifact(
            candidate_id="static-tiny",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="pass",
            security_status="pass",
            cleanup_passed=True,
            target_unchanged=True,
            dynamic_verified=False,
            seq=1,
        ),
        CandidateArtifact(
            candidate_id="dyn-large",
            author="defense-fixer",
            round_index=1,
            diff_lines=14,
            hunk_count=2,
            files_touched=2,
            business_status="pass",
            security_status="pass",
            cleanup_passed=True,
            target_unchanged=True,
            dynamic_verified=True,
            seq=2,
        ),
        CandidateArtifact(
            candidate_id="dyn-warn",
            author="minimal-fixer",
            round_index=1,
            diff_lines=3,
            business_status="pass",
            security_status="pass",
            cleanup_passed=True,
            target_unchanged=True,
            dynamic_verified=True,
            guardrail_warning=True,
            seq=3,
        ),
        CandidateArtifact(
            candidate_id="dyn-small-def",
            author="defense-fixer",
            round_index=1,
            diff_lines=4,
            business_status="pass",
            security_status="pass",
            cleanup_passed=True,
            target_unchanged=True,
            dynamic_verified=True,
            seq=4,
        ),
        CandidateArtifact(
            candidate_id="dyn-small-min",
            author="minimal-fixer",
            round_index=1,
            diff_lines=4,
            business_status="pass",
            security_status="pass",
            cleanup_passed=True,
            target_unchanged=True,
            dynamic_verified=True,
            seq=5,
            metadata=(("strategy", "minimal"),),
        ),
    ]

    # CandidateArtifact must be genuinely hashable (frozen + immutable metadata tuple).
    assert len(set(cands)) == 5

    outcome = arb.rank(cands)
    assert outcome.total_evaluated == 5
    assert outcome.total_passing == 5
    assert outcome.winner is not None
    assert outcome.winner.candidate.candidate_id == "dyn-small-min"
    assert [r.candidate.candidate_id for r in outcome.ranked_passing] == [
        "dyn-small-min",
        "dyn-small-def",
        "dyn-large",
    ]

    # Feedback must report all 5 passing candidates, not the truncated max_selected=3 length.
    decision = loop.evaluate_round(cands)
    assert decision.verdict == "pass"
    assert "from 5 passing / 5 evaluated" in decision.feedback


def test_fail_closed_defaults_and_honest_unknown_never_promoted() -> None:
    arb = DeterministicCandidateArbitrator()
    cands = [
        # Omitting cleanup_passed / target_unchanged MUST default fail-closed (False).
        CandidateArtifact(
            candidate_id="omitted-safety-flags",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="pass",
            security_status="pass",
        ),
        CandidateArtifact(
            candidate_id="unknown-daemon",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="unknown",
            security_status="unknown",
            cleanup_passed=True,
            target_unchanged=True,
            failure_detail="daemon_unreachable",
        ),
        CandidateArtifact(
            candidate_id="cleanup-fail",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="pass",
            security_status="pass",
            cleanup_passed=False,
            target_unchanged=True,
            failure_detail="container cleanup failed",
        ),
        CandidateArtifact(
            candidate_id="target-mutated",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="pass",
            security_status="pass",
            cleanup_passed=True,
            target_unchanged=False,
            failure_detail="source tree mutated",
        ),
    ]
    outcome = arb.rank(cands)
    assert outcome.winner is None
    assert outcome.total_passing == 0
    assert len(outcome.ranked_passing) == 0
    assert len(outcome.rejected) == 4
    assert cands[0].verdict_label == "fail"
    assert cands[1].verdict_label == "unknown"
    assert cands[2].verdict_label == "fail"
    assert cands[3].verdict_label == "fail"


def test_verify_and_evaluate_enforces_bounded_concurrency_and_isolates_exceptions() -> None:
    async def _run() -> None:
        loop = PersistentVerifierLoop(max_rounds=2, max_concurrency=2)
        state = {"active": 0, "peak": 0}

        async def _verify(idx: int) -> CandidateArtifact:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            try:
                await asyncio.sleep(0.03)
                if idx == 2:
                    raise RuntimeError("sandbox daemon timeout")
                return CandidateArtifact(
                    candidate_id=f"c-{idx}",
                    author="minimal-fixer" if idx == 3 else f"fixer-{idx}",
                    round_index=1,
                    diff_lines=2 + idx,
                    business_status="pass",
                    security_status="pass",
                    cleanup_passed=True,
                    target_unchanged=True,
                    dynamic_verified=(idx == 3),
                    seq=idx,
                )
            finally:
                state["active"] -= 1

        decision = await loop.verify_and_evaluate([1, 2, 3, 4, 5, 6], _verify)
        assert state["peak"] <= 2
        assert state["active"] == 0
        # Crashing submission #2 is isolated as fail-closed rejected; sibling c-3 still wins.
        assert decision.verdict == "pass"
        assert decision.winner_id == "c-3"
        assert len(decision.rejected) == 1
        assert "verifier_error: RuntimeError: sandbox daemon timeout" in decision.rejected[0].failure_detail

    asyncio.run(_run())


def test_empty_round_escalates_cleanly() -> None:
    loop = PersistentVerifierLoop()
    decision = loop.evaluate_round([])
    assert decision.verdict == "escalate_exhausted"
    assert decision.round_index == 1
    assert decision.next_recipient == "coordinator"
