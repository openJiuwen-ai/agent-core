"""Hard requirements, soft preferences and coverage remain distinct."""

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.checks import conflicting_count_ids
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.reporting import summarize
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.schema.instruction import Requirement


@pytest.mark.parametrize(
    "enforcement,status,expected,complete",
    [
        ("hard", "failed", "failed", True),
        ("soft", "failed", "passed", True),
        ("hard", "incomplete", "incomplete", False),
        ("soft", "error", "incomplete", False),
        ("hard", "passed", "passed", True),
    ],
)
def test_instruction_status_policy(enforcement, status, expected, complete):
    requirement = Requirement(
        requirement_id="R1", requirement="A preference", category="style", enforcement=enforcement
    )
    result = {"requirement_id": "R1", "status": status, "reason": "Observed evidence", "evidence": {}}
    report = summarize([requirement], [result])
    assert report["status"] == expected
    assert report["coverage_complete"] is complete
    if status == "failed":
        assert report["instruction_issues"][0]["blocking"] is (enforcement == "hard")
    else:
        assert report["instruction_issues"] == []


def test_conflicting_count_rules_have_no_arbitrary_winner():
    requirements = [
        Requirement.model_validate(
            {
                "requirement_id": f"R{count}",
                "requirement": f"Exactly {count} slides",
                "category": "structure",
                "rule": {"type": "slide_count", "exact": count},
            }
        )
        for count in (2, 3)
    ]
    assert conflicting_count_ids(requirements) == {"R2", "R3"}
