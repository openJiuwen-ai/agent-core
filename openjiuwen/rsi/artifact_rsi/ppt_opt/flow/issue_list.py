# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One issue list carried across evaluation rounds.

A finding keeps its id. The default evaluator supplies verified issue status.
Untracked reports still use the original merge. Edit-agent claims are notes.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import EvaluationReport
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json

_OPEN = {"open", "regressed"}
_RESOLVED = {"resolved", "fixed"}


def update_issue_list(root: Path, report: EvaluationReport, *, turn: int) -> dict[str, Any]:
    """Merge this evaluation into the workspace issue list and return the document."""
    path = root / "issue_list.json"
    previous = _load(path)
    if previous.get("evaluation_id") == report.evaluation_id:
        return previous
    document = {
        "turn": turn,
        "evaluation_id": report.evaluation_id,
        "artifact_id": report.artifact_id,
        "issues": (
            _tracked_entries(previous.get("issues") or [], report, turn)
            if report.tracking_version is not None
            else _merge(previous.get("issues") or [], [item.model_dump() for item in report.issues], turn)
        ),
        "hard_constraints": [item.model_dump() for item in report.hard_constraints if item.status == "fail"],
    }
    write_json(path, document)
    return document


def note_repair(root: Path, status_path: Path) -> dict[str, Any] | None:
    """Record the edit agent's claim. The next evaluation still owns the status."""
    path = root / "issue_list.json"
    if not path.is_file() or not status_path.is_file():
        return None
    document = _load(path)
    claims = _load(status_path).get("items") or []
    by_id = {str(item.get("issue_id") or ""): item for item in claims if isinstance(item, dict)}
    if not by_id:
        return document
    for issue in document.get("issues") or []:
        claim = by_id.get(str(issue.get("issue_id") or ""))
        if claim is None:
            continue
        issue["repair_claim"] = str(claim.get("status") or "").strip()
        note = str(claim.get("note") or "").strip()
        if note:
            issue["repair_note"] = note
    write_json(path, document)
    return document


def _tracked_entries(previous: list[dict[str, Any]], report: EvaluationReport, turn: int) -> list[dict[str, Any]]:
    """Project the accepted ledger without recomputing issue status from absence."""
    by_id = {item["issue_id"]: item for item in previous if isinstance(item, dict) and item.get("issue_id")}
    entries = []
    for issue in report.issues:
        prior = by_id.get(issue.issue_id, {})
        entry = {**prior, **issue.model_dump()}
        entry["opened_at_turn"] = prior.get("opened_at_turn", turn)
        if issue.status in _RESOLVED:
            entry["resolved_at_turn"] = prior.get("resolved_at_turn") or turn
            entry["persisted_turns"] = 0
        else:
            entry["resolved_at_turn"] = None
            entry["persisted_turns"] = int(prior.get("persisted_turns") or 0) + (issue.change == "continued")
            if issue.change in {"new", "reopened"}:
                entry["persisted_turns"] = 0
        entries.append(entry)
    return entries


def _merge(previous: list[dict[str, Any]], findings: list[dict[str, Any]], turn: int) -> list[dict[str, Any]]:
    prior = {_key(item): dict(item) for item in previous if isinstance(item, dict)}
    used = {str(item.get("issue_id") or "") for item in prior.values()}
    seen: set[tuple] = set()
    merged: list[dict[str, Any]] = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        key = _key(finding)
        seen.add(key)
        current = prior.get(key)
        if current is None:
            merged.append(_open_issue(finding, _fresh_id(finding, used), turn))
            continue
        status = "regressed" if str(current.get("status") or "") in _RESOLVED else str(current.get("status") or "open")
        if status not in _OPEN:
            status = "open"
        persisted = 0 if str(current.get("status") or "") in _RESOLVED else int(current.get("persisted_turns") or 0) + 1
        merged.append(
            {
                **current,
                **_fields(finding),
                "issue_id": current.get("issue_id"),
                "status": status,
                "persisted_turns": persisted,
                "resolved_at_turn": None,
            }
        )
    for key, current in prior.items():
        if key in seen:
            continue
        if str(current.get("status") or "") in _RESOLVED:
            merged.append(current)
            continue
        merged.append({**current, "status": "resolved", "persisted_turns": 0, "resolved_at_turn": turn})
    return merged


def _open_issue(finding: dict[str, Any], issue_id: str, turn: int) -> dict[str, Any]:
    return {
        **_fields(finding),
        "issue_id": issue_id,
        "status": "open",
        "persisted_turns": 0,
        "resolved_at_turn": None,
        "opened_at_turn": turn,
    }


def _fields(finding: dict[str, Any]) -> dict[str, Any]:
    slides = finding.get("affected_slides") or []
    return {
        "category": str(finding.get("category") or finding.get("probe_id") or ""),
        "severity": str(finding.get("severity") or "medium"),
        "scope": str(finding.get("scope") or ("global" if not slides else "slide")),
        "affected_slides": [value for value in slides if isinstance(value, int) and value >= 1],
        "description": str(finding.get("description") or "").strip(),
        "evidence": str(finding.get("evidence") or "").strip(),
        "impact": str(finding.get("impact") or "").strip(),
        "suggestion": str(finding.get("suggestion") or "").strip(),
    }


def _fresh_id(finding: dict[str, Any], used: set[str]) -> str:
    candidate = str(finding.get("issue_id") or "").strip() or "issue"
    if candidate not in used:
        used.add(candidate)
        return candidate
    number = 2
    while f"{candidate}-{number}" in used:
        number += 1
    chosen = f"{candidate}-{number}"
    used.add(chosen)
    return chosen


def _key(issue: dict[str, Any]) -> tuple:
    slides = tuple(sorted(value for value in (issue.get("affected_slides") or []) if isinstance(value, int)))
    return (
        str(issue.get("category") or issue.get("probe_id") or ""),
        slides,
        _normalized(str(issue.get("description") or "")),
    )


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


__all__ = ["note_repair", "update_issue_list"]
