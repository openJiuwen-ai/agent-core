# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build an Edit Plan from the open items in one evaluation report."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer.schema import (
    DecisionPolicy,
    EvaluationReport,
    Issue,
    IssueSeverity,
    OptimizerEdit,
    OptimizerEditPlan,
    PlanTarget,
)

_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_ACTIONABLE = {"open", "regressed"}
_Scope = Literal["local", "global"]


@dataclass
class _Part:
    source_id: str
    severity: IssueSeverity
    instruction: str
    acceptance: str
    action: str
    deck_wide: bool


def validate_edit_plan(plan: OptimizerEditPlan) -> list[str]:
    """Checks that use only the plan. An empty plan is valid and is not sent to the skill."""
    errors: list[str] = []
    if plan.execution_mode == "regenerate" and plan.optimization_scope != "global":
        errors.append("regenerate_requires_global")
    seen_ids: set[str] = set()
    seen_slides: set[int] = set()
    for edit in plan.edits:
        if edit.edit_id in seen_ids:
            errors.append(f"duplicate_edit:{edit.edit_id}")
        seen_ids.add(edit.edit_id)
        slide = edit.target.slide
        if slide in seen_slides:
            errors.append(f"conflicting_slide:{slide}")
        seen_slides.add(slide)
    return errors


def build_edit_plan(
    report: EvaluationReport,
    policy: DecisionPolicy | None = None,
) -> OptimizerEditPlan:
    """Turn unresolved report items into one plan. No items means an empty plan."""
    chosen = policy or DecisionPolicy()
    by_slide, deck_wide = _collect(report, include_low=report.overall.total_score < chosen.quality_target)
    placed = _place_deck_wide(by_slide, deck_wide)
    if not placed:
        return _empty(report)
    scope: _Scope = "global" if _is_global(placed, deck_wide) else "local"
    parts = [part for slide in sorted(placed) for part in placed[slide]]
    return OptimizerEditPlan(
        plan_id=f"plan-{report.evaluation_id}",
        base_artifact_id=report.artifact_id,
        optimization_scope=scope,
        objective=_objective(parts),
        source_issue_ids=list(dict.fromkeys(part.source_id for part in parts)),
        edits=_edits(placed),
        execution_mode="modify_existing",
    )


def _empty(report: EvaluationReport) -> OptimizerEditPlan:
    return OptimizerEditPlan(
        plan_id=f"plan-{report.evaluation_id}",
        base_artifact_id=report.artifact_id,
    )


def _collect(
    report: EvaluationReport,
    *,
    include_low: bool,
) -> tuple[dict[int, list[_Part]], list[_Part]]:
    by_slide: dict[int, list[_Part]] = {}
    deck_wide: list[_Part] = []
    known = {issue.issue_id for issue in report.issues}
    for issue in report.issues:
        if issue.status not in _ACTIONABLE:
            continue
        if issue.severity == "low" and not include_low:
            continue
        _place(_issue_part(issue), _slides(issue.affected_slides), by_slide, deck_wide)
    for item in report.hard_constraints:
        if item.status != "fail" or item.requirement_id in known:
            continue
        slides = _slides(item.affected_slides)
        part = _Part(
            item.requirement_id,
            "critical",
            f"满足硬约束：{item.requirement}",
            f"硬约束通过：{item.requirement}",
            "hard_constraint",
            not slides,
        )
        _place(part, slides, by_slide, deck_wide)
    return by_slide, deck_wide


def _issue_part(issue: Issue) -> _Part:
    instruction = issue.suggestion or issue.description
    acceptance = issue.impact or f"消除：{issue.description}"
    return _Part(
        issue.issue_id,
        issue.severity,
        instruction,
        acceptance,
        issue.category or "revise",
        issue.scope == "global",
    )


def _slides(numbers: list[int]) -> list[int]:
    seen: list[int] = []
    for number in numbers:
        if number >= 1 and number not in seen:
            seen.append(number)
    return seen


def _place(
    part: _Part,
    slides: list[int],
    by_slide: dict[int, list[_Part]],
    deck_parts: list[_Part],
) -> None:
    if not slides:
        deck_parts.append(part)
        return
    for slide in slides:
        by_slide.setdefault(slide, []).append(part)


def _is_global(by_slide: dict[int, list[_Part]], deck_wide: list[_Part]) -> bool:
    if deck_wide:
        return True
    return any(part.deck_wide for parts in by_slide.values() for part in parts)


def _place_deck_wide(by_slide: dict[int, list[_Part]], deck_wide: list[_Part]) -> dict[int, list[_Part]]:
    """A deck-wide note joins slides the report already named. With no page, it cannot become an edit."""
    if not deck_wide:
        return by_slide
    if not by_slide:
        return {}
    for parts in by_slide.values():
        parts.extend(deck_wide)
    return by_slide


def _edits(by_slide: dict[int, list[_Part]]) -> list[OptimizerEdit]:
    edits: list[OptimizerEdit] = []
    for index, slide in enumerate(sorted(by_slide), start=1):
        parts = by_slide[slide]
        edits.append(
            OptimizerEdit(
                edit_id=f"EDIT-{index:03d}",
                target=PlanTarget(slide=slide),
                action=parts[0].action,
                instruction="；".join(dict.fromkeys(part.instruction for part in parts)),
                acceptance_criteria=list(dict.fromkeys(part.acceptance for part in parts)),
                priority=min((part.severity for part in parts), key=lambda item: _SEVERITY_RANK[item]),
            )
        )
    return edits


def _objective(parts: list[_Part]) -> str:
    texts: list[str] = []
    for part in parts:
        if part.instruction not in texts:
            texts.append(part.instruction)
        if len(texts) == 3:
            break
    return "；".join(texts)


__all__ = ["build_edit_plan", "validate_edit_plan"]
