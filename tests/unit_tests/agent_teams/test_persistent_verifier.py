# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for mode-agnostic PersistentVerifierLoop & DeterministicCandidateArbitrator."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path


def _load_persistent_verifier_module():
    mod_path = (
        Path(__file__).resolve().parents[3]
        / "openjiuwen"
        / "agent_teams"
        / "agent"
        / "scheduling"
        / "persistent_verifier.py"
    )
    spec = importlib.util.spec_from_file_location("openjiuwen_persistent_verifier_test", mod_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pv_mod = _load_persistent_verifier_module()
CandidateArtifact = pv_mod.CandidateArtifact
DeterministicCandidateArbitrator = pv_mod.DeterministicCandidateArbitrator
PersistentVerifierLoop = pv_mod.PersistentVerifierLoop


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
                failure_detail="broke test_nested_extract",
                seq=3,
            ),
        ]
    )
    assert r1.verdict == "reject_rework"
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
                dynamic_verified=True,
                seq=5,
            )
        ]
    )
    assert r2.verdict == "pass"
    assert r2.next_recipient == "coordinator"
    assert r2.winner_id == "r2-min"
    assert len(loop.history) == 3
    assert len(loop.round_decisions) == 2


def test_max_rounds_exhaustion_escalates_to_coordinator() -> None:
    loop = PersistentVerifierLoop(max_rounds=2, coordinator_name="lead")
    loop.evaluate_round(
        [
            CandidateArtifact(
                candidate_id="r1-c1",
                author="fixer-a",
                round_index=1,
                diff_lines=5,
                business_status="fail",
                security_status="pass",
                failure_detail="unit test regression",
            )
        ]
    )
    r2 = loop.evaluate_round(
        [
            CandidateArtifact(
                candidate_id="r2-c1",
                author="fixer-a",
                round_index=2,
                diff_lines=7,
                business_status="pass",
                security_status="fail",
                failure_detail="PoC still triggers",
            )
        ]
    )
    assert r2.verdict == "escalate_exhausted"
    assert r2.next_recipient == "lead"
    assert r2.winner_id is None
    assert "Max rounds (2) exhausted" in r2.feedback


def test_deterministic_arbitration_priority_and_tie_breakers() -> None:
    arb = DeterministicCandidateArbitrator(max_selected=3, preferred_authors=("minimal-fixer",))

    cands = [
        # Static-only tiny diff (should lose to dynamic verified candidates)
        CandidateArtifact(
            candidate_id="static-tiny",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="pass",
            security_status="pass",
            dynamic_verified=False,
            seq=1,
        ),
        # Dynamic verified larger diff
        CandidateArtifact(
            candidate_id="dyn-large",
            author="defense-fixer",
            round_index=1,
            diff_lines=14,
            hunk_count=2,
            files_touched=2,
            business_status="pass",
            security_status="pass",
            dynamic_verified=True,
            seq=2,
        ),
        # Dynamic verified small diff with guardrail warning (+100 penalty)
        CandidateArtifact(
            candidate_id="dyn-warn",
            author="minimal-fixer",
            round_index=1,
            diff_lines=3,
            business_status="pass",
            security_status="pass",
            dynamic_verified=True,
            guardrail_warning=True,
            seq=3,
        ),
        # Dynamic verified small diff by defense-fixer
        CandidateArtifact(
            candidate_id="dyn-small-def",
            author="defense-fixer",
            round_index=1,
            diff_lines=4,
            business_status="pass",
            security_status="pass",
            dynamic_verified=True,
            seq=4,
        ),
        # Dynamic verified identical small diff by minimal-fixer (wins tie-breaker!)
        CandidateArtifact(
            candidate_id="dyn-small-min",
            author="minimal-fixer",
            round_index=1,
            diff_lines=4,
            business_status="pass",
            security_status="pass",
            dynamic_verified=True,
            seq=5,
        ),
    ]

    outcome = arb.rank(cands)
    assert outcome.total_evaluated == 5
    assert outcome.winner is not None
    assert outcome.winner.candidate.candidate_id == "dyn-small-min"
    # Capped to max_selected=3 in strict winning order
    assert [r.candidate.candidate_id for r in outcome.ranked_passing] == [
        "dyn-small-min",
        "dyn-small-def",
        "dyn-large",
    ]


def test_honest_unknown_and_safety_invariants_fail_closed() -> None:
    arb = DeterministicCandidateArbitrator()
    cands = [
        CandidateArtifact(
            candidate_id="unknown-daemon",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="unknown",
            security_status="unknown",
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
            failure_detail="container cleanup failed",
        ),
        CandidateArtifact(
            candidate_id="target-mutated",
            author="minimal-fixer",
            round_index=1,
            diff_lines=2,
            business_status="pass",
            security_status="pass",
            target_unchanged=False,
            failure_detail="source tree mutated",
        ),
    ]
    outcome = arb.rank(cands)
    assert outcome.winner is None
    assert len(outcome.ranked_passing) == 0
    assert len(outcome.rejected) == 3
    assert cands[0].verdict_label == "unknown"
    assert cands[1].verdict_label == "fail"
    assert cands[2].verdict_label == "fail"


def test_verify_and_evaluate_enforces_bounded_concurrency() -> None:
    async def _run() -> None:
        loop = PersistentVerifierLoop(max_rounds=2, max_concurrency=2)
        state = {"active": 0, "peak": 0}

        async def _verify(idx: int) -> CandidateArtifact:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            await asyncio.sleep(0.03)
            state["active"] -= 1
            return CandidateArtifact(
                candidate_id=f"c-{idx}",
                author="minimal-fixer" if idx == 3 else f"fixer-{idx}",
                round_index=1,
                diff_lines=2 + idx,
                business_status="pass",
                security_status="pass",
                dynamic_verified=(idx == 3),
                seq=idx,
            )

        decision = await loop.verify_and_evaluate([1, 2, 3, 4, 5, 6], _verify)
        assert state["peak"] <= 2
        assert state["active"] == 0
        assert decision.verdict == "pass"
        assert decision.winner_id == "c-3"

    asyncio.run(_run())


def test_empty_round_escalates_cleanly() -> None:
    loop = PersistentVerifierLoop()
    decision = loop.evaluate_round([])
    assert decision.verdict == "escalate_exhausted"
    assert decision.next_recipient == "coordinator"
