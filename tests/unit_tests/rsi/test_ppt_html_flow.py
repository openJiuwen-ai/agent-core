"""Exercise the default HTML authoring, conversion, and visual feedback path."""

from contextlib import nullcontext
from pathlib import Path

import pytest
from pptx import Presentation

from openjiuwen.rsi.artifact_rsi.ppt_opt import evaluation, flow
from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import artifact_visual
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import export_deck, pages_directory
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer.plan import build_edit_plan
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter import execute
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import EditPlan, SkillOutcome


@pytest.fixture
def chromium() -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("run playwright install chromium to exercise HTML export")


def _page(pages: Path, number: int, label: str, *, extra: str = "") -> Path:
    source = pages / f"page-{number}.pptx.html"
    source.write_text(
        '<!doctype html><meta charset="UTF-8"><link rel="stylesheet" href="slide.css">'
        f'<main class="slide"><h1 id="title">{label}</h1>{extra}</main>', encoding="utf-8"
    )
    return source


def _css(pages: Path) -> None:
    (pages / "slide.css").write_text(
        "body {margin: 0} .slide {width: 1920px; height: 1080px; background: white; position: relative}"
        "h1 {position: absolute; top: 80px; left: 120px; margin: 0; font-size: 60px}", encoding="utf-8"
    )


def _brief() -> PptBrief:
    return PptBrief(input_kind="topic", topic="示例文稿", status="confirmed")


@pytest.mark.asyncio
async def test_default_export_visual_issues_and_edit_loop(tmp_path, monkeypatch, chromium) -> None:
    async def author(call):
        pages = Path(call.workspace) / "pages"
        if call.operation == "generate":
            _css(pages)
            _page(pages, 1, "第一页")
            _page(pages, 2, "第二页", extra='<p style="position:absolute;left:1930px">Off canvas</p>')
        else:
            _page(pages, 2, "第二页已修改")
        return SkillOutcome()

    def make_executor(model, *, html_only):
        assert html_only
        return author

    monkeypatch.setattr(execute, "agent_executor", make_executor)
    generated = await execute.generate(_brief(), workspace=tmp_path, request_id="generate", model=object())
    assert generated.status == "success", generated
    base = execute.resolve_artifact(tmp_path, generated.artifact.file_uri)
    exported = Presentation(base)
    assert len(exported.slides) == 2
    assert any(shape.has_text_frame and "第一页" in shape.text for shape in exported.slides[0].shapes)

    monkeypatch.setattr(evaluation, "review_run", lambda *args, **kw: {"status": "passed", "coverage_complete": True})
    monkeypatch.setattr(artifact_visual, "get_client", nullcontext)

    def visual_review(client, model, original, current, validity):
        assert original == current and current.is_file()
        if current.name == "slide_01.png":
            return {"verdict": "pass", "valid": True, "issues": []}
        selector = validity["text_geometry"][0]["selector"]
        return {"verdict": "revise", "valid": True, "issues": [{
            "kind": "hierarchy", "selector": selector, "description": "标题层级不清楚", "suggestion": "强调标题",
        }]}

    monkeypatch.setattr(artifact_visual, "call_visual_review", visual_review)
    report = await flow._evaluate(base, _brief(), "做文稿", tmp_path / "round", "ppt-v0", "eval-1", "model")
    assert report.visual_coverage_complete is True
    assert not report.overall.ready_for_delivery
    assert any(issue.category == "spatial.overflow" and issue.affected_slides == [2] for issue in report.issues)
    assert any(issue.category == "spatial.visual" and issue.affected_slides == [2] for issue in report.issues)
    plan = build_edit_plan(report).to_adapter_plan()
    assert [edit.target.slide for edit in plan.edits] == [2]
    assert "强调标题" in plan.edits[0].instruction

    modified = await execute.modify(plan, base_pptx=base, workspace=tmp_path, request_id="modify", model=object())
    assert modified.status == "success", modified
    updated = execute.resolve_artifact(tmp_path, modified.artifact.file_uri)
    assert updated != base
    assert (pages_directory(updated) / "page-1.pptx.html").read_bytes() == (
        pages_directory(base) / "page-1.pptx.html"
    ).read_bytes()
    assert any(shape.has_text_frame and "第二页已修改" in shape.text for shape in Presentation(updated).slides[1].shapes)

    (pages_directory(updated) / "page-2.pptx.html").unlink()
    incomplete = await flow._evaluate(updated, _brief(), "做文稿", tmp_path / "missing", "ppt-v1", "eval-2", "model")
    assert incomplete.visual_coverage_complete is False
    assert not incomplete.coverage_complete and not incomplete.overall.ready_for_delivery


@pytest.mark.asyncio
@pytest.mark.parametrize(("write_first", "unchanged"), [(False, "1、2"), (True, "2")])
async def test_modify_rejects_targets_without_html_changes(tmp_path, monkeypatch, write_first, unchanged) -> None:
    base = tmp_path / "base.pptx"
    deck = Presentation()
    for _ in range(2):
        deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(base)
    pages = pages_directory(base)
    pages.mkdir(parents=True)
    _page(pages, 1, "第一页")
    _page(pages, 2, "第二页")

    async def author(call):
        if write_first:
            _page(Path(call.workspace) / "pages", 1, "第一页已修改")
        return SkillOutcome(summary="两页都已修改")

    async def unexpected_export(*args, **kwargs):
        pytest.fail("未写回的修改不应进入导出")

    monkeypatch.setattr(execute, "agent_executor", lambda *args, **kw: author)
    monkeypatch.setattr(execute, "export_deck", unexpected_export)
    plan = EditPlan.model_validate({
        "plan_id": "plan-test",
        "optimization_scope": "local",
        "edits": [
            {"edit_id": f"edit-{number}", "target": {"slide": number}, "instruction": "修改标题"}
            for number in (1, 2)
        ],
    })

    result = await execute.modify(plan, base_pptx=base, workspace=tmp_path, request_id="no-write", model=object())

    assert result.status == "failed" and result.artifact is None
    assert f"第 {unchanged} 页" in result.execution.summary
    assert "第一页已修改" not in (pages / "page-1.pptx.html").read_text(encoding="utf-8")
    assert not list((tmp_path / "artifacts").glob("*.pptx"))


@pytest.mark.asyncio
async def test_default_generate_rejects_agent_owned_pptx(tmp_path, monkeypatch) -> None:
    async def author(call):
        path = Path(call.output_pptx)
        Presentation().save(path)
        return SkillOutcome(pptx_path=str(path))

    monkeypatch.setattr(execute, "agent_executor", lambda *args, **kw: author)
    result = await execute.generate(_brief(), workspace=tmp_path, request_id="direct", model=object())
    assert result.status == "failed"
    assert not list((tmp_path / "artifacts").glob("*.pptx"))


@pytest.mark.asyncio
async def test_export_blocks_invisible_changes_on_target_slides(tmp_path, chromium) -> None:
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    revised = tmp_path / "revised"
    revised.mkdir()
    for pages in (baseline, revised):
        _css(pages)
        _page(pages, 1, "Original title")
        _page(pages, 2, "Other title")
    _page(revised, 1, "Original title", extra="<!-- Edited -->\n<p hidden>Edited</p>")
    _page(revised, 2, "Visible change")

    output = tmp_path / "out.pptx"
    with pytest.raises(ValueError, match="渲染画面仍与修改前相同：第 1 页"):
        await export_deck(revised, output, baseline=baseline, compare_pages=(1, 2))
    assert not output.exists()


@pytest.mark.asyncio
async def test_export_rejects_remote_resource(tmp_path, chromium) -> None:
    _css(tmp_path)
    _page(tmp_path, 1, "Remote", extra='<img src="https://example.invalid/image.png">')
    with pytest.raises(ValueError, match="resource unavailable.*example.invalid"):
        await export_deck(tmp_path, tmp_path / "out.pptx")
