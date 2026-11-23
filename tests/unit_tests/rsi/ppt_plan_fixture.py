"""Deterministic edit plan for flow tests. The live path uses the edit-plan agent."""

from __future__ import annotations

from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import OptimizerEdit, OptimizerEditPlan, PlanTarget
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json


async def plan_deck(root, report, review_dir, pptx, model):
    del root, pptx, model
    edits = []
    for index, issue in enumerate(report.issues, start=1):
        slide = issue.affected_slides[0] if issue.affected_slides else 1
        text = issue.suggestion or issue.description
        edits.append(
            OptimizerEdit(
                edit_id=f"EDIT-{index:03d}",
                target=PlanTarget(slide=slide),
                action=issue.category or "revise",
                instruction=text,
                acceptance_criteria=[issue.impact or text],
                priority=issue.severity,
            )
        )
    plan = OptimizerEditPlan(
        plan_id=f"plan-{report.evaluation_id}",
        base_artifact_id=report.artifact_id,
        source_issue_ids=[issue.issue_id for issue in report.issues],
        edits=edits,
    )
    write_json(Path(review_dir) / "edit_plan.json", plan.model_dump())
    return plan
