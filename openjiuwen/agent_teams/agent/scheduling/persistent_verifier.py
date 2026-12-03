# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Mode-agnostic persistent verifier loop with deterministic candidate arbitration.

Decouples multi-round peer verification and candidate arbitration from
``dispatch_mode == "scheduled"`` so ``autonomous`` and ``group_chat`` teams can
run stateful read-only verifiers that:

- Retain cross-round evaluation history and an authoritative internal round
  counter so ``max_rounds`` cannot be bypassed by stale caller metadata.
- Route structured rejection feedback directly back to the authoring teammate
  (``reject_rework``) without waking the coordinator until a candidate passes
  or ``max_rounds`` is exhausted.
- Enforce a strict fail-closed eligibility gate (``cleanup_passed`` and
  ``target_unchanged`` default to ``False``; honest ``"unknown"`` results,
  failed cleanup, or mutated targets are never promoted to ``"pass"``).
- Rank passing candidates deterministically (dynamic behavioral verification >
  static-only, minimal safe diff, preferred author tie-breaker, earliest seq).
- Bound parallel candidate verification via an ``asyncio.Semaphore`` with
  per-candidate exception isolation so one crashing verifier never drops
  sibling results or leaves orphan tasks.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal, Sequence

from openjiuwen.core.common.logging import team_logger

CheckStatus = Literal["pass", "fail", "unknown"]
DecisionVerdict = Literal["pass", "reject_rework", "escalate_exhausted"]

DEFAULT_MAX_ROUNDS = 2
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_MAX_SELECTED = 4


@dataclass(frozen=True)
class CandidateArtifact:
    """Immutable, hashable verification outcome for one submitted candidate."""

    candidate_id: str
    author: str
    round_index: int
    diff_lines: int
    hunk_count: int = 1
    files_touched: int = 1
    business_status: CheckStatus = "unknown"
    security_status: CheckStatus = "unknown"
    cleanup_passed: bool = False
    target_unchanged: bool = False
    dynamic_verified: bool = False
    guardrail_warning: bool = False
    failure_detail: str = ""
    seq: int = 0
    metadata: tuple[tuple[str, Any], ...] = ()

    @property
    def is_eligible(self) -> bool:
        """Strict fail-closed gate: every required invariant must explicitly pass."""
        return (
            self.business_status == "pass"
            and self.security_status == "pass"
            and bool(self.cleanup_passed)
            and bool(self.target_unchanged)
        )

    @property
    def verdict_label(self) -> CheckStatus:
        """Return three-valued status (``pass``, ``fail``, or honest ``unknown``)."""
        if self.is_eligible:
            return "pass"
        if self.business_status == "fail" or self.security_status == "fail":
            return "fail"
        safety_failed = not self.cleanup_passed or not self.target_unchanged
        if self.business_status == "pass" and self.security_status == "pass" and safety_failed:
            return "fail"
        return "unknown"


@dataclass(frozen=True)
class RankedCandidate:
    """Deterministically scored passing candidate."""

    rank: int
    candidate: CandidateArtifact
    score: int
    risk_penalty: int
    rationale: str


@dataclass(frozen=True)
class ArbitrationOutcome:
    """Result of deterministic arbitration over a batch of candidates."""

    ranked_passing: tuple[RankedCandidate, ...]
    rejected: tuple[CandidateArtifact, ...]
    total_evaluated: int
    total_passing: int

    @property
    def winner(self) -> RankedCandidate | None:
        """Return the top-ranked passing candidate, or ``None`` if none passed."""
        return self.ranked_passing[0] if self.ranked_passing else None


@dataclass(frozen=True)
class VerificationDecision:
    """Structured round decision emitted by ``PersistentVerifierLoop``."""

    verdict: DecisionVerdict
    next_recipient: str
    round_index: int
    winner_id: str | None = None
    score: int = 0
    ranked_passing: tuple[RankedCandidate, ...] = ()
    rejected: tuple[CandidateArtifact, ...] = ()
    feedback: str = ""


class DeterministicCandidateArbitrator:
    """Zero-LLM-token arbitrator ranking eligible candidates deterministically."""

    def __init__(
        self,
        *,
        max_selected: int = DEFAULT_MAX_SELECTED,
        preferred_authors: Sequence[str] = ("minimal-fixer",),
    ) -> None:
        self.max_selected = max(1, int(max_selected))
        self.preferred_authors = tuple(str(a) for a in preferred_authors if a)

    @staticmethod
    def compute_score(candidate: CandidateArtifact) -> tuple[int, int]:
        """Compute deterministic ``(score, risk_penalty)`` for an eligible candidate.

        Formula::

            score = 1000
                    - 2 * diff_lines
                    - 10 * hunk_count
                    - 25 * max(0, files_touched - 1)
                    - risk_penalty
        """
        risk_penalty = 100 if candidate.guardrail_warning else 0
        extra_files = max(0, int(candidate.files_touched) - 1)
        score = (
            1000
            - 2 * max(0, int(candidate.diff_lines))
            - 10 * max(0, int(candidate.hunk_count))
            - 25 * extra_files
            - risk_penalty
        )
        return int(score), int(risk_penalty)

    def _author_priority(self, author: str) -> int:
        try:
            return self.preferred_authors.index(author)
        except ValueError:
            return len(self.preferred_authors)

    def rank(self, candidates: Sequence[CandidateArtifact]) -> ArbitrationOutcome:
        """Partition into eligible vs. rejected and rank eligible candidates."""
        eligible: list[CandidateArtifact] = []
        rejected: list[CandidateArtifact] = []
        for cand in candidates:
            if cand.is_eligible:
                eligible.append(cand)
            else:
                rejected.append(cand)

        scored: list[tuple[tuple[Any, ...], CandidateArtifact, int, int]] = []
        for cand in eligible:
            score, risk_penalty = self.compute_score(cand)
            # Strictly ordered sort key (smaller tuple = higher rank):
            # 1. Dynamic behavioral pass > static-only pass
            # 2. Higher deterministic score (smallest safe diff)
            # 3. Fewest diff lines, fewest files touched, fewest hunks
            # 4. Preferred author tie-breaker
            # 5. Earliest seq, then candidate_id
            key = (
                0 if cand.dynamic_verified else 1,
                -score,
                max(0, int(cand.diff_lines)),
                max(0, int(cand.files_touched)),
                max(0, int(cand.hunk_count)),
                self._author_priority(cand.author),
                int(cand.seq),
                cand.candidate_id,
            )
            scored.append((key, cand, score, risk_penalty))

        scored.sort(key=lambda item: item[0])

        ranked: list[RankedCandidate] = []
        for idx, (_, cand, score, risk_penalty) in enumerate(scored, start=1):
            tier = "dynamic+static pass" if cand.dynamic_verified else "static pass"
            rationale = (
                f"rank #{idx}: {cand.author} ({tier}, score={score}, "
                f"diff_lines={cand.diff_lines}, hunks={cand.hunk_count}, "
                f"files={cand.files_touched}, penalty={risk_penalty})"
            )
            ranked.append(
                RankedCandidate(
                    rank=idx,
                    candidate=cand,
                    score=score,
                    risk_penalty=risk_penalty,
                    rationale=rationale,
                )
            )

        return ArbitrationOutcome(
            ranked_passing=tuple(ranked[: self.max_selected]),
            rejected=tuple(rejected),
            total_evaluated=len(candidates),
            total_passing=len(ranked),
        )


class PersistentVerifierLoop:
    """Mode-agnostic stateful verifier with peer rejection handoff & arbitration."""

    def __init__(
        self,
        *,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        coordinator_name: str = "coordinator",
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        arbitrator: DeterministicCandidateArbitrator | None = None,
    ) -> None:
        self.max_rounds = max(1, int(max_rounds))
        self.coordinator_name = str(coordinator_name or "coordinator")
        self.max_concurrency = max(1, int(max_concurrency))
        self.arbitrator = arbitrator or DeterministicCandidateArbitrator()
        self._round_index = 0
        self._history: list[CandidateArtifact] = []
        self._round_decisions: list[VerificationDecision] = []

    @property
    def current_round(self) -> int:
        """Return the authoritative count of evaluated rounds."""
        return self._round_index

    @property
    def history(self) -> tuple[CandidateArtifact, ...]:
        """Return all evaluated candidate artifacts across rounds."""
        return tuple(self._history)

    @property
    def round_decisions(self) -> tuple[VerificationDecision, ...]:
        """Return all emitted round decisions in order."""
        return tuple(self._round_decisions)

    def reset(self) -> None:
        """Reset round counter, candidate history, and emitted decisions."""
        self._round_index = 0
        self._history.clear()
        self._round_decisions.clear()

    def get_author_feedback(self, author: str) -> list[str]:
        """Return structured failure details recorded for ``author`` across prior rounds."""
        out: list[str] = []
        for cand in self._history:
            if cand.author != author or cand.is_eligible:
                continue
            out.append(
                f"round={cand.round_index} {cand.candidate_id} "
                f"(verdict={cand.verdict_label}, biz={cand.business_status}, "
                f"sec={cand.security_status}, cleanup={cand.cleanup_passed}, "
                f"unchanged={cand.target_unchanged}): {cand.failure_detail}"
            )
        return out

    def evaluate_round(
        self,
        candidates: Sequence[CandidateArtifact],
    ) -> VerificationDecision:
        """Arbitrate a round of verified candidates using authoritative internal round count."""
        self._round_index += 1
        current_round = self._round_index

        if not candidates:
            decision = VerificationDecision(
                verdict="escalate_exhausted",
                next_recipient=self.coordinator_name,
                round_index=current_round,
                feedback="No candidates submitted for verification.",
            )
            self._round_decisions.append(decision)
            return decision

        self._history.extend(candidates)
        arb = self.arbitrator.rank(candidates)

        if arb.winner is not None:
            decision = VerificationDecision(
                verdict="pass",
                next_recipient=self.coordinator_name,
                round_index=current_round,
                winner_id=arb.winner.candidate.candidate_id,
                score=arb.winner.score,
                ranked_passing=arb.ranked_passing,
                rejected=arb.rejected,
                feedback=(
                    f"Selected winner '{arb.winner.candidate.candidate_id}' "
                    f"by {arb.winner.candidate.author} (score={arb.winner.score}) "
                    f"from {arb.total_passing} passing / {arb.total_evaluated} evaluated."
                ),
            )
            self._round_decisions.append(decision)
            return decision

        summary = "; ".join(
            f"{c.candidate_id}[{c.author}](verdict={c.verdict_label},"
            f"biz={c.business_status},sec={c.security_status},"
            f"cleanup={c.cleanup_passed},unchanged={c.target_unchanged}): {c.failure_detail}"
            for c in candidates
        )
        primary_author = candidates[0].author

        if current_round < self.max_rounds:
            decision = VerificationDecision(
                verdict="reject_rework",
                next_recipient=primary_author,
                round_index=current_round,
                rejected=arb.rejected,
                feedback=f"Round {current_round} rejected -> @{primary_author} rework: {summary}",
            )
        else:
            decision = VerificationDecision(
                verdict="escalate_exhausted",
                next_recipient=self.coordinator_name,
                round_index=current_round,
                rejected=arb.rejected,
                feedback=f"Max rounds ({self.max_rounds}) exhausted: {summary}",
            )
        self._round_decisions.append(decision)
        return decision

    async def verify_and_evaluate(
        self,
        submissions: Sequence[Any],
        verifier_fn: Callable[[Any], CandidateArtifact | Awaitable[CandidateArtifact]],
    ) -> VerificationDecision:
        """Run ``verifier_fn`` concurrently with bounded ``max_concurrency`` and fault isolation.

        If an individual ``verifier_fn`` raises an exception (e.g. sandbox timeout
        or daemon disconnect), it is converted into a fail-closed ``unknown``
        ``CandidateArtifact`` so healthy sibling candidates still finish and the
        round always produces a durable ``VerificationDecision``.
        """
        if not submissions:
            return self.evaluate_round(())

        semaphore = asyncio.Semaphore(self.max_concurrency)
        next_round = self._round_index + 1

        async def _run_one(item: Any) -> CandidateArtifact:
            async with semaphore:
                res = verifier_fn(item)
                if inspect.isawaitable(res):
                    return await res
                return res

        raw_results = await asyncio.gather(
            *(_run_one(item) for item in submissions),
            return_exceptions=True,
        )

        evaluated: list[CandidateArtifact] = []
        for idx, (item, res) in enumerate(zip(submissions, raw_results, strict=True), start=1):
            if isinstance(res, CandidateArtifact):
                evaluated.append(res)
            elif isinstance(res, BaseException):
                if isinstance(res, asyncio.CancelledError):
                    raise res
                team_logger.warning(
                    "PersistentVerifierLoop verifier_fn failed on submission %d: %s",
                    idx,
                    res,
                )
                cid = str(getattr(item, "candidate_id", None) or f"submission-{idx}")
                author = str(getattr(item, "author", None) or "unknown")
                evaluated.append(
                    CandidateArtifact(
                        candidate_id=cid,
                        author=author,
                        round_index=next_round,
                        diff_lines=0,
                        business_status="unknown",
                        security_status="unknown",
                        cleanup_passed=False,
                        target_unchanged=False,
                        failure_detail=f"verifier_error: {type(res).__name__}: {res}",
                    )
                )
            else:
                evaluated.append(
                    CandidateArtifact(
                        candidate_id=f"submission-{idx}",
                        author="unknown",
                        round_index=next_round,
                        diff_lines=0,
                        business_status="unknown",
                        security_status="unknown",
                        cleanup_passed=False,
                        target_unchanged=False,
                        failure_detail=f"invalid_verifier_return: {type(res).__name__}",
                    )
                )

        return self.evaluate_round(evaluated)


__all__ = [
    "ArbitrationOutcome",
    "CandidateArtifact",
    "CheckStatus",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_MAX_ROUNDS",
    "DEFAULT_MAX_SELECTED",
    "DecisionVerdict",
    "DeterministicCandidateArbitrator",
    "PersistentVerifierLoop",
    "RankedCandidate",
    "VerificationDecision",
]
