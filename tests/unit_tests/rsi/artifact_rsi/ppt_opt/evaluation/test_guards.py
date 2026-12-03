"""Semantic editing guards retain the ReDeck behavior."""

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.guards import font_sizes, validate_repair
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.visual import issue_regressions


def test_layout_change_preserves_text():
    before = '<html><body><p style="margin:0">Hello</p></body></html>'
    assert validate_repair(before, before.replace("margin:0", "margin:20px")).accepted
    assert not validate_repair(before, before.replace("Hello", "Goodbye")).accepted


def test_collision_to_clearance_is_partial_improvement():
    assert not issue_regressions({"text_collision_count": 1}, {"text_clearance_count": 1})
    assert issue_regressions({}, {"text_clip_count": 1}) == ["text_clip_count"]


def test_bad_css_font_size_preserves_semantic_verdict():
    original = '<p style="font-size: 16.5px">Original</p>'
    candidate = '<p style="font-size: 1.2.3px; font: bold 12..px / 1.2 sans-serif">Original</p>'
    assert font_sizes(original) == [16.5]
    assert font_sizes('<p style="font: bold .5px/1.2 sans-serif">Valid</p>') == [0.5]
    assert font_sizes(candidate) == []
    assert validate_repair(original, candidate).accepted
    assert not validate_repair(original, candidate.replace("Original", "Changed")).accepted
