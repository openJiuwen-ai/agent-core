"""Strict requirement policy and evidence validation."""

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.evidence import validate_evidence
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.schema.instruction import (
    InstructionDecision,
    Requirement,
    validate_requirements,
)


def requirement(**overrides):
    return Requirement.model_validate(
        {"requirement_id": "R1", "requirement": "Include risks", "category": "content", **overrides}
    )


def test_policy_defaults_and_visual_must_be_hard():
    assert requirement().enforcement == "hard"
    assert requirement(category="style").enforcement == "soft"
    assert requirement(category="style", enforcement="hard").enforcement == "hard"
    with pytest.raises(BaseError):
        requirement(category="visual_quality", enforcement="soft")


@pytest.mark.parametrize("values", [[], [requirement(), requirement()]])
def test_requirements_must_be_nonempty_and_have_unique_ids(values):
    with pytest.raises(BaseError):
        validate_requirements(values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"scope_slide_ids": []},
        {"scope_slide_ids": [1, 1]},
        {"requirement": " "},
        {"rule": {"type": "slide_count", "min": 4, "max": 2}},
        {"rule": {"type": "slide_count", "exact": 2, "min": 1}},
        {"rule": {"type": "slide_count"}},
        {"scope_slide_ids": [1], "rule": {"type": "slide_count", "exact": 2}},
    ],
)
def test_ambiguous_requirements_rejected(overrides):
    with pytest.raises(BaseError):
        requirement(**overrides)


def test_invalid_page_and_object_evidence_rejected():
    pages = [{"slide_id": 1, "objects": [{"object_id": "title"}]}]
    raw = {
        "requirement_id": "R1",
        "status": "failed",
        "reason": "Missing requested material",
        "suggestion": "Add risks",
        "evidence": {
            "affected_slides": [1],
            "inspected_slide_ids": [1],
            "object_refs": ["fabricated"],
        },
    }
    with pytest.raises(BaseError):
        validate_evidence(InstructionDecision.model_validate(raw), requirement(), pages)
    raw["evidence"]["object_refs"] = ["title"]
    raw["evidence"]["affected_slides"] = [2]
    with pytest.raises(BaseError):
        validate_evidence(InstructionDecision.model_validate(raw), requirement(), pages)


def test_missing_content_can_use_complete_scope_evidence():
    decision = InstructionDecision.model_validate(
        {
            "requirement_id": "R1",
            "status": "failed",
            "reason": "No risks anywhere on the inspected deck",
            "finding_type": "missing_content",
            "suggestion": "Add a risks section",
            "evidence": {"affected_slides": [], "inspected_slide_ids": [1], "object_refs": []},
        }
    )
    validate_evidence(decision, requirement(), [{"slide_id": 1, "objects": []}])


def test_style_cannot_pass_using_text_only_evidence():
    decision = InstructionDecision.model_validate(
        {
            "requirement_id": "R1",
            "status": "passed",
            "reason": "Looks simple",
            "evidence": {"affected_slides": [], "inspected_slide_ids": [1]},
        }
    )
    with pytest.raises(BaseError):
        validate_evidence(decision, requirement(category="style"), [{"slide_id": 1, "objects": []}])
