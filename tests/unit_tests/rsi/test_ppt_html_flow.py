"""Exercise the default HTML authoring, conversion, and visual feedback path."""

import asyncio
import json
from subprocess import CalledProcessError
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from pptx import Presentation

from openjiuwen.rsi.artifact_rsi.ppt_opt import confirm_brief, evaluation, flow
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents import host_skill
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import agent as assembly_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.brief import PptTaskSpec
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import artifact_visual, coordinator, grade
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.utils.image_ops import PROBE_IMAGE_MAX_SIZE, image_to_base64
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reading import evidence_context
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.rollback import restore_html_pages
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import resolve_artifact
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import export_deck, pages_directory
from tests.unit_tests.rsi.ppt_grade_fixture import GradeJudge, fixed_records


@pytest.fixture
def chromium() -> None:
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("run playwright install chromium to exercise HTML export")
    except Exception as exc:
        if str(exc) != "Connection closed while reading from the driver":
            raise
        pytest.skip("Playwright driver could not start; check its system dependencies (e.g. libatomic.so.1)")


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


def _brief() -> PptTaskSpec:
    return PptTaskSpec(topic="示例文稿")


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["generated", "fixed_failure", "fallback"])
async def test_probes_share_page_snapshots_and_approved_reference(tmp_path, monkeypatch, chromium, scenario) -> None:
    pptx = tmp_path / "deck.pptx"
    pages = pages_directory(pptx)
    pages.mkdir(parents=True)
    _css(pages)
    source = _page(pages, 1, "Generated slide", extra='<img src="chart.svg" alt="Chart">')
    second = _page(pages, 2, "Second slide")
    (pages / "chart.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="50"><rect width="100" height="50"/></svg>',
        encoding="utf-8",
    )
    await export_deck(pages, pptx)
    fallback = scenario == "fallback"
    if fallback:
        source.unlink()
        second.unlink()
    approved = {
        "outline": {"revision": 2, "slides": [{"index": 1, "title": "Approved title"}]},
        "content": {"revision": 3, "pages": [
            {"index": 1, "title": "Opening", "body": "Approved claim"},
            {"index": 2, "title": "Closing", "body": "Required closing"},
        ]},
    }
    run = flow.prepare_review_input(pptx, _brief(), "Review", tmp_path / "input", approved_context=approved)
    assert (run / "slide_code").exists() is fallback
    captured = await asyncio.to_thread(artifact_visual.capture_artifact, pptx, tmp_path / "visual", 2)
    snapshots, errors = captured
    assert bool(errors) is fallback
    fixed_pages = []

    def run_worker(command, **kwargs):
        request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        assert request["artifact_html"] is (not fallback)
        fixed_pages.extend(request["pages"])
        if not fallback:
            assert Path(fixed_pages[0]["source"]) == source
            assert fixed_pages[0]["png"] == snapshots[0]["png"]
            assert any(item["has_image"] for item in fixed_pages[0]["objects"])
        frozen_source = Path(request["source_dir"]) / "approved_content.json"
        assert json.loads(frozen_source.read_text(encoding="utf-8")) == {
            **approved, "requirement": "Review", "brief": _brief().model_dump(mode="json"),
        }
        assert "Approved title" not in frozen_source.with_name("paper_full.md").read_text(encoding="utf-8")
        if scenario == "fixed_failure":
            raise CalledProcessError(1, command)
        Path(request["output_dir"], "result.json").write_text(
            json.dumps({"probes": [{"probe_id": "D04", "status": "passed", "issues": []}]}), encoding="utf-8",
        )

    monkeypatch.setattr(coordinator.subprocess, "run", run_worker)
    report = await asyncio.to_thread(
        evaluation.review_run, run, tmp_path / "review", {"probes": ["D04"]},
        artifact_snapshots=None if fallback else snapshots,
    )
    assert report["probes"][0]["status"] == ("error" if scenario == "fixed_failure" else "passed")

    judge = GradeJudge(monkeypatch, failures=[("PPT03", 2)])
    sent = {}

    def capture_judgment(model, prompt, content, **kwargs):
        payload = json.loads(content[0]["text"] if isinstance(content, list) else content)
        if "probes" in payload:
            key = (next(iter(payload["probes"])), tuple(int(number) for number in payload["slides"]))
            sent[key] = (payload, content if isinstance(content, list) else [])
        return judge.reply(model, prompt, content, **kwargs)

    monkeypatch.setattr(grade, "_judge", capture_judgment)
    result = await asyncio.to_thread(
        grade.grade_deck, tmp_path, 3, {"requirement": "Review"},
        [(1, "PPTX-only text"), (2, "PPTX-only text")], captured, "model", fixed_records=report["probes"],
        review_request=tmp_path / "review" / "request.json",
    )
    deck, media = sent["PPT03", (1, 2)]
    assert deck["approved_coverage"] == approved
    assert deck["page_evidence"] == evidence_context(fixed_pages)
    assert "Generated slide" in deck["slides"]["1"] and "PPTX-only text" not in deck["slides"]["1"]
    assert any(issue.source_probe == "PPT03" for issue in result.issues)
    if fallback:
        assert not media
        single, images = sent["PPT05", (1,)]
        assert not images and single["page_evidence"] == evidence_context(fixed_pages[:1])
    else:
        single, _ = sent["PPT05", (1,)]
        assert single["approved_coverage"]["content"]["pages"] == approved["content"]["pages"][:1]
        assert single["page_evidence"] == evidence_context(fixed_pages[:1])
        assert [part["image_url"]["url"] for part in media if part["type"] == "image_url"] == [
            image_to_base64(fixed_pages[0]["png"], max_size=PROBE_IMAGE_MAX_SIZE)
        ]


@pytest.mark.asyncio
async def test_exported_deck_reports_spatial_issues(tmp_path, monkeypatch, chromium) -> None:
    base = tmp_path / "deck.pptx"
    pages = pages_directory(base)
    pages.mkdir(parents=True)
    _css(pages)
    _page(pages, 1, "第一页")
    _page(pages, 2, "第二页", extra='<p style="position:absolute;left:1930px">Off canvas</p>')
    await export_deck(pages, base)
    exported = Presentation(base)
    assert len(exported.slides) == 2
    assert any(shape.has_text_frame and "第一页" in shape.text for shape in exported.slides[0].shapes)

    worker_endpoints = []

    def run_worker(command, **kwargs):
        request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        worker_endpoints.append(tuple(kwargs["env"].get(name) for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL")))
        assert "fixture-worker-key" not in Path(command[-1]).read_text(encoding="utf-8")
        Path(request["output_dir"], "result.json").write_text(
            json.dumps({"probes": fixed_records(slides=request["scope_slide_ids"])}), encoding="utf-8",
        )

    monkeypatch.setattr(coordinator.subprocess, "run", run_worker)
    grader = GradeJudge(monkeypatch)

    model = SimpleNamespace(model_client_config=SimpleNamespace(
        api_key="fixture-worker-key", api_base="https://worker.example/v1",
    ))
    report = await flow._evaluate(base, _brief(), "做文稿", tmp_path / "round", "ppt-v0", "eval-1", "model", model)
    assert worker_endpoints == [("fixture-worker-key", "https://worker.example/v1")]
    assert report.visual_coverage_complete is True
    assert not report.ready_for_delivery
    assert report.total_score == 100
    assert grader.calls[0] == "generate"
    assert Counter(grader.calls[1:]) == {"text": 9}
    assert any(issue.category == "spatial.overflow" and issue.affected_slides == [2] for issue in report.issues)
    assert all(issue.category != "spatial.visual" for issue in report.issues)

    updated = tmp_path / "updated.pptx"
    revised = pages_directory(updated)
    revised.mkdir(parents=True)
    _css(revised)
    _page(revised, 1, "第一页")
    _page(revised, 2, "第二页已修改")
    await export_deck(revised, updated)
    previously_reviewed = json.loads(Path(report.native_reports["visual"]).read_text(encoding="utf-8"))
    next_visual = await asyncio.to_thread(
        artifact_visual.review_artifact_visual, updated, tmp_path / "next-visual", 2, baseline=previously_reviewed,
    )
    assert {probe["execution"] for probe in next_visual["pages"]["1"]["probes"]} == {"reused"}
    assert {probe["execution"] for probe in next_visual["pages"]["2"]["probes"]} == {"executed"}
    assert all(len(page["probes"]) == 13 and "review" not in page for page in next_visual["pages"].values())
    regression, rollback = flow.compare_regressions(report, report, next_visual, previously_reviewed)
    assert not regression.passed and rollback == [2]

    restored = await restore_html_pages(tmp_path, updated, base, [2], "restore-2")
    restored_file = resolve_artifact(tmp_path, restored["file_uri"])
    assert (pages_directory(restored_file) / "page-2.pptx.html").read_bytes() == (pages / "page-2.pptx.html").read_bytes()
    assert await restore_html_pages(tmp_path, updated, base, [2], "restore-2") == restored

    kept = pages_directory(base)
    (kept / "page-2.pptx.html").unlink()
    incomplete = await flow._evaluate(base, _brief(), "做文稿", tmp_path / "missing", "ppt-v0", "eval-2", "model")
    assert incomplete.visual_coverage_complete is False
    assert not incomplete.coverage_complete and not incomplete.ready_for_delivery
    assert incomplete.total_score == pytest.approx(100 * 16 / 23)
    assert incomplete.overall.layout_aesthetics is None
    assert grader.calls[0] == "generate"
    assert Counter(grader.calls[1:]) == {"text": 11}

    (kept / "page-2.pptx.html").write_text("<main>Invalid slide</main>", encoding="utf-8")
    failed_render = await flow._evaluate(base, _brief(), "Review", tmp_path / "render-error", "ppt-v0", "eval-3", "model")
    assert not failed_render.coverage_complete
    deck_probe = next(item for item in failed_render.ppt_bench.probes if item.probe_id == "PPT03")
    assert deck_probe.parts[0].status == "incomplete"
    assert "Shared review pages unavailable: [2]" in deck_probe.parts[0].reason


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
async def test_export_rejects_zero_size_wrapper(tmp_path, chromium) -> None:
    _css(tmp_path)
    source = _page(tmp_path, 1, "标题")
    source.write_text(
        '<!doctype html><meta charset="UTF-8"><link rel="stylesheet" href="slide.css">'
        '<main class="slide"><section class="wrap"><h1 id="title">标题</h1></section></main>',
        encoding="utf-8",
    )
    css = (tmp_path / "slide.css").read_text(encoding="utf-8")
    (tmp_path / "slide.css").write_text(
        css + ".wrap{position:relative} h1{position:absolute;left:80px;top:80px}",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="zero-size box drops its content"):
        await export_deck(tmp_path, tmp_path / "out.pptx")


@pytest.mark.asyncio
async def test_design_repairs_zero_width_container_before_publishing(tmp_path, monkeypatch, chromium) -> None:
    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.agents.design.create_ppt_design_agent", lambda **kwargs: object(),
    )
    prompts = []

    async def invoke(_agent, inputs, root):
        pages, = (root / "attempts").glob("*/design-pages")
        prompts.append(inputs["query"])
        if len(prompts) == 1:
            _css(pages)
            _page(pages, 1, "Cover").write_text(
                '<!doctype html><link rel="stylesheet" href="slide.css">'
                '<main class="slide" style="width:1920px;height:1080px">'
                '<section class="toc-item" style="position:absolute;height:56px">'
                '<h1>Agenda</h1></section></main>',
                encoding="utf-8",
            )
        else:
            with (pages / "slide.css").open("a", encoding="utf-8") as stylesheet:
                stylesheet.write(".toc-item{width:580px}")
        return {}

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair.invoke_with_thought", invoke)
    result = await flow._design(_brief(), tmp_path, object())

    assert result.status == "success"
    assert result.artifact.version == "V0"
    assert len(prompts) == 2
    assert "page-1.pptx.html: zero-size box drops its content" in prompts[1]
    assert "section.toc-item" in prompts[1]
    assert "0×56" in prompts[1]
    deck = Presentation(tmp_path / "artifacts" / "ppt-v0.pptx")
    assert any(shape.has_text_frame and shape.text == "Agenda" for shape in deck.slides[0].shapes)


@pytest.mark.asyncio
async def test_default_flow_generates_and_repairs_without_ppt_skills(tmp_path, monkeypatch, chromium):
    monkeypatch.setattr(host_skill, "_host_root", lambda: tmp_path / "empty-host")
    stages = []

    async def align(*args):
        return flow.BriefTurn(brief=_brief())

    def build_agent(_model, **kwargs):
        return kwargs

    def write_json(path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def run_worker(command, **kwargs):
        request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        write_json(Path(request["output_dir"], "result.json"), {"probes": fixed_records(request["scope_slide_ids"])})

    def write_pages(pages, text_left):
        _css(pages)
        text = f'<p style="position:absolute;left:{text_left}px;top:250px">Example paragraph</p>'
        for number, title, extra in ((1, "First slide", ""), (2, "Second slide", text)):
            page = _page(pages, number, title, extra=extra)
            html = page.read_text(encoding="utf-8").replace(
                'class="slide"', 'class="slide" style="width:1920px;height:1080px"',
            )
            page.write_text(html, encoding="utf-8")

    async def invoke(agent, inputs, root):
        stage = inputs["conversation_id"]
        stages.append(stage)
        assert [type(rail).__name__ for rail in agent["rails"]] == ["SysOperationRail"]
        if stage == "ppt-design":
            assert "否则按内置 HTML 规则写页" in inputs["query"]
            pages, = (root / "attempts").glob("*/design-pages")
            write_pages(pages, 1930)
        else:
            assert stage == "ppt-edit"
            page_agent, = agent["subagents"]
            assert [type(rail.fork_for_agent()).__name__ for rail in page_agent.rails] == ["SysOperationRail"]
            assert "没有适用技能时" in page_agent.system_prompt
            review = root / "rounds" / "1"
            issues = json.loads((review / "issue_list.json").read_text(encoding="utf-8"))["issues"]
            issue_id = next(issue["issue_id"] for issue in issues if issue["category"] == "spatial.overflow")
            repaired, = (root / "attempts").glob("*/repaired-pages")
            write_json(repaired.parent / "edit_plan.json", {
                "plan_id": "repair-overflow", "base_artifact_id": "ppt-v0", "source_issue_ids": [issue_id],
                "edits": [{
                    "edit_id": "edit-2", "target": {"slide": 2}, "action": "visual_design",
                    "instruction": "Bring the overflow text into the slide",
                    "acceptance_criteria": ["All text is inside the slide"], "source_issue_ids": [issue_id],
                }],
            })
            write_json(repaired.parent / "repair_status.json", {
                "plan_id": "repair-overflow", "items": [{"issue_id": issue_id, "status": "fixed"}],
            })
            write_pages(repaired, 120)
        return {}

    monkeypatch.setattr(assembly_agent, "create_deep_agent", build_agent)
    monkeypatch.setattr(coordinator.subprocess, "run", run_worker)
    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair.invoke_with_thought", invoke)
    GradeJudge(monkeypatch)

    args = {"workspace": tmp_path, "rounds": 1, "model": object(), "align_brief": align}
    waiting = await flow.run_rounds("Make a presentation", **args)
    confirm_brief(tmp_path, waiting.brief_revision)
    result = await flow.run_rounds("Make a presentation", **args)

    assert stages == ["ppt-design", "ppt-edit"], result.stop_reason
    assert result.task["current_iteration"] == 1
    assert result.artifact.artifact.version == "V1"
    for version in (0, 1):
        assert len(Presentation(tmp_path / "artifacts" / f"ppt-v{version}.pptx").slides) == 2
        assert (tmp_path / "rounds" / str(version + 1) / "evaluation_report.json").is_file()
    logs = [json.loads(line) for line in (tmp_path / "logs" / "pipeline.log").read_text(encoding="utf-8").splitlines()]
    notices = [row for row in logs if row["metadata"]["event"] == "ppt.skills.unavailable"]
    assert len(notices) == 1
    assert notices[0]["log_level"] == "INFO"


@pytest.mark.asyncio
async def test_export_rejects_remote_resource(tmp_path, chromium) -> None:
    _css(tmp_path)
    _page(tmp_path, 1, "Remote", extra='<img src="https://example.invalid/image.png">')
    with pytest.raises(ValueError, match="resource unavailable.*example.invalid"):
        await export_deck(tmp_path, tmp_path / "out.pptx")
