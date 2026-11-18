"""Semantic editing guards retain the ReDeck behavior."""

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.guards import validate_repair
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.visual import issue_regressions


def test_layout_change_preserves_text():
    before = '<html><body><p style="margin:0">Hello</p></body></html>'
    assert validate_repair(before, before.replace("margin:0", "margin:20px")).accepted
    assert not validate_repair(before, before.replace("Hello", "Goodbye")).accepted


def test_collision_to_clearance_is_partial_improvement():
    assert not issue_regressions({"text_collision_count": 1}, {"text_clearance_count": 1})
    assert issue_regressions({}, {"text_clip_count": 1}) == ["text_clip_count"]
