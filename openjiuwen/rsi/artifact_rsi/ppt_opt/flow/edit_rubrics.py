# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rubrics for one edit round: passed probes to protect, named probes to fix.

The evaluator still owns the score and the issue list. This file only gives
the edit agent the focus / pass / fail text for the pages it is about to change.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.issue_types import ISSUE_TYPE_DEFS
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import SUPPORTED_PROBES
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import EvaluationReport, Issue, ProbeGradeReport, ScoredProbe

_PROMPTS = Path(__file__).resolve().parents[1] / "evaluation" / "_source" / "prompts" / "probes"
_HEADING = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_UNRESOLVED = {"open", "regressed"}


def edit_rubrics(report: EvaluationReport, workspace: Path) -> dict:
    """Return guard rubrics for passed probes and fix rubrics for open issues."""
    dynamic = _load_dynamic(workspace, report)
    return {
        "guard": _guard(report, dynamic),
        "fix": _fix(report, dynamic),
    }


def write_edit_rubrics(path: Path, report: EvaluationReport, workspace: Path) -> dict:
    """Write the edit-round rubric packet next to the issue list."""
    packet = edit_rubrics(report, workspace)
    write_json(path, packet)
    return packet


def _guard(report: EvaluationReport, dynamic: dict) -> list[dict]:
    bench = report.ppt_bench
    if not isinstance(bench, ProbeGradeReport):
        return []
    entries = []
    for probe in bench.probes:
        if probe.status != "passed":
            continue
        rubric = _rubric_for(probe.probe_id, dynamic)
        if rubric is None:
            continue
        entries.append(_entry(probe.probe_id, rubric, _passed_slides(probe), rubric["scope"]))
    return entries


def _fix(report: EvaluationReport, dynamic: dict) -> list[dict]:
    grouped: dict[str, list[Issue]] = {}
    for issue in report.issues:
        if issue.status not in _UNRESOLVED:
            continue
        for probe_id in _probe_ids(issue):
            issues = grouped.setdefault(probe_id, [])
            if all(item.issue_id != issue.issue_id for item in issues):
                issues.append(issue)
    entries = []
    for probe_id, issues in grouped.items():
        rubric = _rubric_for(probe_id, dynamic)
        if rubric is None:
            continue
        covers, slides = _issue_coverage(issues)
        entry = _entry(probe_id, rubric, slides, covers)
        entry["issue_ids"] = [issue.issue_id for issue in issues]
        entries.append(entry)
    return entries


def _entry(probe_id: str, rubric: dict, slides: list[int], covers: str) -> dict:
    return {
        "probe_id": probe_id,
        "kind": rubric["kind"],
        "covers": "deck" if covers == "deck" else "slides",
        "slides": slides,
        "focus": rubric["focus"],
        "pass_if": rubric["pass_if"],
        "fail_if": rubric["fail_if"],
    }


def _issue_coverage(issues: list[Issue]) -> tuple[str, list[int]]:
    slides: set[int] = set()
    deck = False
    for issue in issues:
        pages = [number for number in issue.affected_slides if isinstance(number, int) and number >= 1]
        if issue.scope == "global" or not pages:
            deck = True
        slides.update(pages)
    if deck:
        return "deck", sorted(slides)
    return "slides", sorted(slides)


def _passed_slides(probe: ScoredProbe) -> list[int]:
    slides = {number for number in probe.affected_slides if isinstance(number, int) and number >= 1}
    for part in probe.parts:
        if part.status != "passed":
            continue
        slides.update(number for number in part.affected_slides if isinstance(number, int) and number >= 1)
    return sorted(slides)


def _probe_ids(issue: Issue) -> list[str]:
    found: list[str] = []
    named = issue.source_probe.strip()
    if named:
        found.append(named)
    for item in issue.source_probes:
        text = item.strip()
        if text and text not in found:
            found.append(text)
    return found


def _load_dynamic(workspace: Path, report: EvaluationReport) -> dict:
    bench = report.ppt_bench
    if not isinstance(bench, ProbeGradeReport) or not bench.probe_file:
        return {}
    path = workspace / bench.probe_file
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    probes = data.get("probes") if isinstance(data, dict) else None
    return probes if isinstance(probes, dict) else {}


def _rubric_for(probe_id: str, dynamic: dict) -> dict | None:
    definition = dynamic.get(probe_id)
    if isinstance(definition, dict):
        focus, passed, failed = (definition.get(key) for key in ("focus", "pass_if", "fail_if"))
        if all(isinstance(value, str) and value.strip() for value in (focus, passed, failed)):
            return {
                "kind": "dynamic",
                "scope": "deck" if definition.get("scope") == "deck" else "slide",
                "focus": focus.strip(),
                "pass_if": passed.strip(),
                "fail_if": failed.strip(),
            }
    fixed = _fixed_text(probe_id)
    if fixed is None:
        return None
    focus, passed, failed = fixed
    return {
        "kind": "fixed",
        "scope": "deck" if _fixed_is_deck(probe_id) else "slide",
        "focus": focus,
        "pass_if": passed,
        "fail_if": failed,
    }


def _fixed_is_deck(probe_id: str) -> bool:
    return any(item.probe_id == probe_id and item.is_deck_level for item in ISSUE_TYPE_DEFS.values())


def _fixed_text(probe_id: str) -> tuple[str, str, str] | None:
    if probe_id not in SUPPORTED_PROBES:
        return None
    matches = sorted(_PROMPTS.glob(f"{probe_id}_*.md"))
    if len(matches) != 1:
        return None
    try:
        text = matches[0].read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    focus = _section(text, "Focus")
    passed = _section(text, "Pass if")
    failed = _section(text, "Fail if")
    if not (focus and passed and failed):
        return None
    return focus, passed, failed


def _section(text: str, heading: str) -> str:
    matches = list(_HEADING.finditer(text))
    wanted = re.compile(rf"{re.escape(heading)}(?:\s*[-–—]\s*\S.*)?", re.IGNORECASE)
    sections = []
    for index, match in enumerate(matches):
        title = match.group(1)
        if not wanted.fullmatch(title):
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        if body:
            sections.append(body if title.casefold() == heading.casefold() else f"### {title}\n\n{body}")
    return "\n\n".join(sections)


__all__ = ["edit_rubrics", "write_edit_rubrics"]
