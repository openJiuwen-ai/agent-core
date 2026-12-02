# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Edit-round rubric packet: guard passed probes, fix only named open issues."""

from __future__ import annotations

import json
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.edit import plan_sources
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import SUPPORTED_PROBES
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.edit_rubrics import edit_rubrics, write_edit_rubrics
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import (
    EvaluationReport,
    GradeScores,
    Issue,
    ProbeGradeReport,
    ProbeTally,
    ScoredProbe,
)


def _report(tmp_path: Path) -> EvaluationReport:
    probe_file = Path("briefs") / "revision-0.probes.json"
    (tmp_path / probe_file).parent.mkdir(parents=True)
    (tmp_path / probe_file).write_text(
        json.dumps(
            {
                "probes": {
                    "PPT01": {
                        "dimension": "layout_aesthetics",
                        "scope": "slide",
                        "focus": "标题和正文对比度足够",
                        "pass_if": "文字能从底色上读出来",
                        "fail_if": "文字和底色过近",
                        "evidence_required": "页码和色值",
                    },
                    "PPT02": {
                        "dimension": "readability",
                        "scope": "deck",
                        "focus": "叙事顺序清楚",
                        "pass_if": "页序能独立读完",
                        "fail_if": "页序前后矛盾",
                        "evidence_required": "页序",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return EvaluationReport(
        evaluation_id="eval-1",
        artifact_id="ppt-v1",
        overall=GradeScores(
            comprehensiveness=None,
            insight=None,
            instruction_following=None,
            readability=None,
            layout_aesthetics=None,
            visual_text_consistency=None,
        ),
        ppt_bench=ProbeGradeReport(
            status="complete",
            probe_file=probe_file.as_posix(),
            probe_sha256=None,
            scoring_sha256=None,
            dynamic=ProbeTally(passed=1, total=2),
            fixed=ProbeTally(passed=1, total=3),
            probes=[
                ScoredProbe(
                    probe_id="PPT01",
                    dimension="layout_aesthetics",
                    status="passed",
                    reason="第2页对比度够",
                    affected_slides=[2],
                ),
                ScoredProbe(
                    probe_id="PPT02",
                    dimension="readability",
                    status="failed",
                    reason="顺序乱",
                    affected_slides=[1],
                ),
                ScoredProbe(
                    probe_id="C01",
                    dimension="fixed_probes",
                    status="passed",
                    reason="章节都在",
                    affected_slides=[1, 2],
                ),
                ScoredProbe(
                    probe_id="D02",
                    dimension="fixed_probes",
                    status="failed",
                    reason="第3页数字不符",
                    affected_slides=[3],
                ),
                ScoredProbe(
                    probe_id="C99",
                    dimension="fixed_probes",
                    status="passed",
                    reason="没有对应 rubric 文件",
                    affected_slides=[1],
                ),
            ],
        ),
        issues=[
            Issue(
                issue_id="ISSUE-3",
                category="numeric_error",
                severity="high",
                affected_slides=[3],
                description="第3页增长率写错",
                source_probe="D02",
            ),
            Issue(
                issue_id="ISSUE-CLOSED",
                category="missing_section",
                severity="medium",
                description="已经解决",
                status="resolved",
                source_probe="C01",
            ),
            Issue(
                issue_id="ISSUE-NOTE",
                category="readability",
                severity="low",
                affected_slides=[1],
                description="没有探针编号",
                source_probe="instruction:visual",
            ),
        ],
    )


def test_edit_rubrics_guard_passed_probes_and_name_open_fixes(tmp_path: Path) -> None:
    packet = edit_rubrics(_report(tmp_path), tmp_path)

    guard = {item["probe_id"]: item for item in packet["guard"]}
    assert set(guard) == {"PPT01", "C01"}
    assert guard["PPT01"]["covers"] == "slides"
    assert guard["PPT01"]["slides"] == [2]
    assert guard["PPT01"]["kind"] == "dynamic"
    assert guard["PPT01"]["focus"] == "标题和正文对比度足够"
    assert "读出来" in guard["PPT01"]["pass_if"]
    assert guard["C01"]["covers"] == "deck"
    assert guard["C01"]["kind"] == "fixed"
    assert "required sections" in guard["C01"]["focus"]
    assert "Required section missing" in guard["C01"]["fail_if"]
    assert "Do not flag" not in guard["C01"]["pass_if"]

    fix = {item["probe_id"]: item for item in packet["fix"]}
    assert set(fix) == {"D02"}
    assert fix["D02"]["issue_ids"] == ["ISSUE-3"]
    assert fix["D02"]["covers"] == "slides"
    assert fix["D02"]["slides"] == [3]
    assert "Quoted figures match source" in fix["D02"]["pass_if"]
    assert "PPT02" not in fix
    assert "C99" not in guard


def test_edit_rubrics_fix_only_unresolved_issues_with_valid_rules(tmp_path: Path) -> None:
    report = _report(tmp_path)
    probe_path = tmp_path / report.ppt_bench.probe_file
    definitions = json.loads(probe_path.read_text(encoding="utf-8"))
    definitions["probes"]["custom-probe"] = definitions["probes"]["PPT02"]
    definitions["probes"]["incomplete-probe"] = {"focus": "Focus", "pass_if": "Pass", "fail_if": []}
    probe_path.write_text(json.dumps(definitions), encoding="utf-8")
    report.issues.extend([
        Issue(
            issue_id="ISSUE-4",
            category="density_imbalance",
            severity="medium",
            status="regressed",
            affected_slides=[4],
            description="Layout is cramped again",
            source_probe="B09",
            source_probes=["B09", "A01", "custom-probe", "A05", "incomplete-probe"],
        ),
        Issue(
            issue_id="ISSUE-5",
            category="density_imbalance",
            severity="medium",
            affected_slides=[2, 4],
            description="Layout is cramped",
            source_probes=["B09", "D06"],
        ),
    ])

    fix = {item["probe_id"]: item for item in edit_rubrics(report, tmp_path)["fix"]}

    assert set(fix) == {"D02", "B09", "A01", "custom-probe", "D06"}
    assert fix["custom-probe"]["kind"] == "dynamic"
    assert fix["B09"]["issue_ids"] == ["ISSUE-4", "ISSUE-5"]
    assert fix["B09"]["slides"] == [2, 4]
    assert fix["D06"]["issue_ids"] == ["ISSUE-5"]


def test_edit_rubrics_loads_all_registered_static_rules(tmp_path: Path) -> None:
    report = _report(tmp_path)
    report.ppt_bench.probes = [
        ScoredProbe(probe_id=probe_id, dimension="fixed_probes", status="passed", reason="", affected_slides=[1])
        for probe_id in sorted(SUPPORTED_PROBES)
    ]

    guard = {item["probe_id"]: item for item in edit_rubrics(report, tmp_path)["guard"]}

    assert {probe_id for probe_id, item in guard.items() if item["kind"] == "fixed"} == SUPPORTED_PROBES
    assert [line for line in guard["B09"]["fail_if"].splitlines() if line.startswith("### ")] == [
        "### Fail if - sparse_content",
        "### Fail if - cramped_content",
        "### Fail if - element_undersized",
        "### Fail if - column_height_mismatch",
    ]
    assert [line for line in guard["D06"]["pass_if"].splitlines() if line.startswith("### ")] == [
        "### Pass if — Spelling",
        "### Pass if — Grammar",
        "### Pass if — Language Consistency",
    ]
    assert "Do not flag" not in guard["B09"]["fail_if"]
    assert "## Fail if" not in guard["D06"]["pass_if"]


def test_plan_sources_lists_pages_and_existing_materials(tmp_path: Path) -> None:
    pages = tmp_path / "deck" / "pages"
    pages.mkdir(parents=True)
    (pages / "page-1.pptx.html").write_text("<html></html>", encoding="utf-8")
    (pages / "page-2.pptx.html").write_text("<html></html>", encoding="utf-8")
    notes = tmp_path / "notes.md"
    notes.write_text("增长率是 12%。", encoding="utf-8")
    (tmp_path / "brief.json").write_text(
        json.dumps({"reference_materials": [str(notes), "不是文件的说明"], "templates": []}),
        encoding="utf-8",
    )
    (tmp_path / "content.json").write_text("{}", encoding="utf-8")
    (tmp_path / "task.json").write_text(
        json.dumps({"source_materials": [str(notes)], "source_templates": [str(tmp_path / "missing.pptx")]}),
        encoding="utf-8",
    )

    sources = plan_sources(tmp_path, pages)

    assert sources["brief_path"] == tmp_path / "brief.json"
    assert sources["outline_path"] is None
    assert sources["content_path"] == tmp_path / "content.json"
    assert [Path(path).name for path in sources["page_paths"]] == ["page-1.pptx.html", "page-2.pptx.html"]
    assert sources["material_paths"] == [str(notes)]
    assert sources["template_paths"] == []


def test_write_edit_rubrics_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "review" / "edit_rubrics.json"
    write_edit_rubrics(path, _report(tmp_path), tmp_path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert [item["probe_id"] for item in saved["guard"]] == ["PPT01", "C01"]
    assert saved["fix"][0]["probe_id"] == "D02"
