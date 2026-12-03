import json

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import _HTML_FORMAT
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair import require_html_pages, require_repair_status
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import SLIDE_AUTHORING_RULES


def test_html_format_hint_includes_export_rules():
    assert SLIDE_AUTHORING_RULES in _HTML_FORMAT
    assert "嵌套不超过 15 层" in _HTML_FORMAT


def test_html_pages_must_be_consecutive_slides(tmp_path):
    page = tmp_path / "page-1.pptx.html"
    page.write_text("<div class='slide' style='width:1920px;height:1080px'></div>", encoding="utf-8")
    require_html_pages(tmp_path)
    page.write_text("<div class='slide'></div>", encoding="utf-8")
    with pytest.raises(ValueError, match="1920"):
        require_html_pages(tmp_path)
    (tmp_path / "page-3.pptx.html").write_text(
        "<div class='slide' style='width:1920px;height:1080px'></div>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="连续编号"):
        require_html_pages(tmp_path)


def test_html_pages_reject_script_and_display_contents(tmp_path):
    page = tmp_path / "page-1.pptx.html"
    page.write_text(
        "<div class='slide' style='width:1920px;height:1080px'><script>bad()</script></div>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="script"):
        require_html_pages(tmp_path)
    page.write_text(
        "<div class='slide' style='width:1920px;height:1080px;display:contents'></div>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="display:contents"):
        require_html_pages(tmp_path)


def test_repair_status_requires_each_issue(tmp_path):
    path = tmp_path / "repair_status.json"
    path.write_text(json.dumps({
        "plan_id": "plan-001",
        "items": [{"issue_id": "ISSUE-1", "status": "done", "note": ""}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="fixed 或 unresolved"):
        require_repair_status(path, {"ISSUE-1"})
    path.write_text(json.dumps({
        "plan_id": "plan-001",
        "items": [{"issue_id": "ISSUE-1", "status": "fixed", "note": "已改"}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="ISSUE-2"):
        require_repair_status(path, {"ISSUE-1", "ISSUE-2"})
    require_repair_status(path, {"ISSUE-1"})


@pytest.mark.asyncio
async def test_invalid_outline_file_is_sent_back(tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import _invoke_outline

    outline = tmp_path / "outline.json"
    seen = []

    class Agent:
        async def invoke(self, inputs):
            seen.append(inputs["query"])
            if len(seen) == 1:
                outline.write_text("{", encoding="utf-8")
                return {"output": "大纲已完成"}
            outline.write_text(json.dumps({
                "slides": [{
                    "index": 1,
                    "title": "封面",
                    "description": "开场",
                    "badge": "cover",
                }],
            }, ensure_ascii=False), encoding="utf-8")
            return {"output": "大纲已完成"}

    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.agents.outline.create_ppt_outline_agent",
        lambda **kwargs: Agent(),
    )
    await _invoke_outline(tmp_path, outline, object())
    saved = json.loads(outline.read_text(encoding="utf-8"))
    assert saved["slides"][0]["title"] == "封面"
    assert "校验错误" in seen[1]
    assert "slides" in seen[1]
    assert seen[1].count("badge 只能是 cover、closing 或 null") == 1
