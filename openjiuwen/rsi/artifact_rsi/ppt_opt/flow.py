# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One requirement through brief, draft, evaluation, Edit Plan, and modify.

The round cap lives here. The optimizer only turns one report into a plan.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief, parse_ppt_brief
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer import EvaluationReport, decide
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer.schema import (
    HardConstraintResult,
    Issue,
    OverallScore,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter import SkillResult, generate, modify, resolve_artifact
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import ArtifactRecord, ExecutionReport

_SLIDE_XML = re.compile(r"(?:^|/)ppt/slides/slide(\d+)\.xml$")
_TEXT = re.compile(r"<a:t[^>]*>(.*?)</a:t>")
_SEVERITY = {"critical": "critical", "major": "high", "minor": "low"}


@dataclass
class BriefTurn:
    """One brief step. A question means the loop is waiting, not generating."""

    brief: PptBrief | None = None
    question: str = ""


@dataclass
class FlowResult:
    """Where a K-round run stopped, and the artifact it last produced."""

    status: str
    stop_reason: str
    task: dict[str, Any]
    brief: PptBrief | None = None
    question: str = ""
    artifact: SkillResult | None = None


async def run_rounds(
    requirement: str,
    *,
    workspace: str | Path,
    rounds: int,
    model: Any = None,
    model_name: str = "gpt-5.5",
    align_brief: Callable[..., Awaitable[BriefTurn]] | None = None,
    generate_deck: Callable[..., Awaitable[SkillResult]] | None = None,
    evaluate_deck: Callable[..., Awaitable[EvaluationReport]] | None = None,
    modify_deck: Callable[..., Awaitable[SkillResult]] | None = None,
) -> FlowResult:
    """Run the draft, then at most ``rounds`` evaluate-plan-modify cycles."""
    if rounds < 1:
        raise ValueError("rounds must be at least 1")
    text = requirement.strip()
    if not text:
        raise ValueError("requirement is required")
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    resumed = _resume_draft(root, rounds)
    if resumed is None:
        task = _task(rounds)
        _save(root, task)

        task["status"] = "BRIEF_ALIGN"
        _save(root, task)
        turn = await (align_brief or _align_brief)(text, root, model)
        if turn.brief is None:
            task["status"] = "WAIT_USER"
            task["stop_reason"] = "需要确认 Brief"
            _save(root, task)
            return FlowResult("WAIT_USER", task["stop_reason"], task, question=turn.question or "需要补充需求")
        if turn.brief.input_kind == "edit":
            return _stop(root, task, "编辑不走这轮生成", brief=turn.brief)
        task["brief_id"] = turn.brief.topic or turn.brief.input_kind
        (root / "brief.json").write_text(turn.brief.model_dump_json(indent=2), encoding="utf-8")

        task["status"] = "GENERATE"
        _save(root, task)
        draft = await (generate_deck or _generate)(turn.brief, root, model)
        if draft.status != "success" or draft.artifact is None:
            return _stop(root, task, f"初稿生成失败：{draft.execution.summary}", brief=turn.brief)
        current = draft
        task["current_artifact"] = draft.artifact.model_dump()
        task["best_artifact_id"] = draft.artifact.artifact_id
        _save(root, task)
    else:
        turn, current, task = resumed
        _save(root, task)

    for iteration in range(1, rounds + 1):
        artifact_id = current.artifact.artifact_id if current.artifact is not None else ""
        pptx = resolve_artifact(root, current.artifact.file_uri) if current.artifact is not None else None
        evaluation_id = f"eval-{artifact_id}-r{iteration}"
        review_dir = root / "rounds" / str(iteration)
        task["status"] = "RENDER"
        _save(root, task)
        task["status"] = "EVALUATE"
        _save(root, task)
        try:
            report = await (evaluate_deck or _evaluate)(
                pptx, turn.brief, text, review_dir, artifact_id, evaluation_id, model_name, model
            )
        except Exception as exc:
            return _stop(root, task, f"评估失败：{exc}", brief=turn.brief, artifact=current)
        report_path = review_dir / "evaluation_report.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        task["latest_evaluation_id"] = report.evaluation_id

        task["status"] = "DECIDE"
        _save(root, task)
        plan = decide(report)
        (review_dir / "edit_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        task["pending_edit_plan_id"] = plan.plan_id
        if not plan.edits:
            reason = "达到质量目标" if report.overall.total_score >= 85 else "没有可执行的修改"
            task["status"] = "COMPLETED"
            task["stop_reason"] = reason
            task["pending_edit_plan_id"] = None
            _save(root, task)
            return FlowResult("COMPLETED", reason, task, brief=turn.brief, artifact=current)

        task["status"] = "PLAN"
        _save(root, task)
        task["status"] = "EXECUTE"
        _save(root, task)
        try:
            revised = await (modify_deck or _modify)(
                plan.to_adapter_plan(), pptx, root, f"flow-modify-{iteration}", model
            )
        except Exception as exc:
            return _stop(root, task, f"修改失败：{exc}", brief=turn.brief, artifact=current)
        if revised.status != "success" or revised.artifact is None:
            return _stop(root, task, f"修改失败：{revised.execution.summary}", brief=turn.brief, artifact=current)
        current = revised
        task["current_iteration"] = iteration
        task["current_artifact"] = revised.artifact.model_dump()
        task["pending_edit_plan_id"] = None
        _save(root, task)

    return _stop(root, task, "达到最大优化轮次", artifact=current, brief=turn.brief)


def prepare_review_input(pptx: Path, brief: PptBrief, requirement: str, run_path: Path) -> Path:
    """Turn one pptx into the HTML run directory ``review_run`` reads."""
    run_path.mkdir(parents=True, exist_ok=True)
    slides = _slide_texts(pptx)
    code = _fresh_dir(run_path / "slide_code")
    blueprint_slides = []
    for number, text in slides:
        proposition = text.splitlines()[0].strip() if text.strip() else "本页"
        (code / f"slide_{number:02d}.html").write_text(_page(number, text), encoding="utf-8")
        blueprint_slides.append(
            {"slide_id": number, "role": "body", "primary_proposition": proposition[:200]}
        )
    source = _fresh_dir(run_path / "source_pack")
    (source / "paper_full.md").write_text(_source(brief, requirement), encoding="utf-8")
    (run_path / "blueprint.json").write_text(
        json.dumps({"slides": blueprint_slides}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (run_path / "run_manifest.json").write_text(
        json.dumps(
            {"case": "deck", "blueprint": "blueprint.json", "source_dir": "source_pack"},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return run_path


def requirements_from_brief(brief: PptBrief) -> list[dict[str, Any]]:
    """Structured requirements the instruction check can score."""
    items: list[dict[str, Any]] = []
    if brief.topic:
        items.append(
            {
                "requirement_id": "topic",
                "requirement": f"围绕主题：{brief.topic}",
                "category": "content",
                "enforcement": "hard",
            }
        )
    count = brief.slide_count
    if count is not None and count.stated:
        rule: dict[str, Any] = {"type": "slide_count"}
        if count.target is not None:
            rule["exact"] = count.target
        else:
            if count.min is not None:
                rule["min"] = count.min
            if count.max is not None:
                rule["max"] = count.max
        items.append(
            {
                "requirement_id": "slide-count",
                "requirement": "页数符合 Brief",
                "category": "structure",
                "enforcement": "hard",
                "rule": rule,
            }
        )
    for index, item in enumerate(brief.hard_requirements, start=1):
        items.append(
            {
                "requirement_id": f"hard-{index}",
                "requirement": item,
                "category": "content",
                "enforcement": "hard",
            }
        )
    if brief.visual_requirements:
        items.append(
            {
                "requirement_id": "visual",
                "requirement": brief.visual_requirements,
                "category": "style",
                "enforcement": "soft",
            }
        )
    return items


def report_from_review(payload: dict[str, Any], artifact_id: str, evaluation_id: str) -> EvaluationReport:
    """Map one review_run payload onto the report the optimizer reads."""
    quality = str(payload.get("quality_status") or payload.get("status") or "incomplete")
    instruction = str(payload.get("instruction_status") or quality)
    instruction_score = _status_score(instruction)
    quality_score = _status_score(quality)
    total = round(instruction_score * 0.3 + quality_score * 0.7, 1)
    issues = [_quality_issue(item, index) for index, item in enumerate(payload.get("issues") or [], start=1)]
    issues.extend(_instruction_issue(item) for item in payload.get("instruction_issues") or [])
    constraints = [
        HardConstraintResult(
            requirement_id=str(item.get("requirement_id") or item.get("issue_id") or ""),
            requirement=str(item.get("description") or ""),
            status="fail",
            evidence=_evidence_text(item.get("evidence")),
            affected_slides=_slides(item),
        )
        for item in payload.get("instruction_issues") or []
        if item.get("blocking")
    ]
    return EvaluationReport(
        evaluation_id=evaluation_id,
        artifact_id=artifact_id,
        overall=OverallScore(
            instruction_following=instruction_score,
            presentation_quality=quality_score,
            total_score=total,
            ready_for_delivery=payload.get("status") == "passed",
        ),
        hard_constraints=constraints,
        issues=issues,
        recommended_next_action=str(payload.get("status") or ""),
    )


async def _align_brief(requirement: str, workspace: Path, model: Any) -> BriefTurn:
    if model is None:
        raise RuntimeError("没有可执行的模型")
    from openjiuwen.rsi.artifact_rsi.ppt_opt.brief import create_ppt_brief_agent

    agent = create_ppt_brief_agent(workspace=workspace / "brief-agent", model=model)
    result = await agent.invoke({"query": requirement, "conversation_id": "ppt-flow"})
    if isinstance(result, dict) and result.get("result_type") == "interrupt":
        return BriefTurn(question=_interrupt_question(result))
    reply = _reply_text(result)
    try:
        return BriefTurn(brief=parse_ppt_brief(reply))
    except Exception:
        return BriefTurn(question=reply or "需要补充需求")


async def _generate(brief: PptBrief, workspace: Path, model: Any) -> SkillResult:
    return await generate(brief, workspace=workspace, request_id="flow-generate", model=model)


async def _modify(plan, base_pptx: Path, workspace: Path, request_id: str, model: Any) -> SkillResult:
    return await modify(plan, base_pptx=base_pptx, workspace=workspace, request_id=request_id, model=model)


async def _evaluate(
    pptx: Path,
    brief: PptBrief,
    requirement: str,
    review_dir: Path,
    artifact_id: str,
    evaluation_id: str,
    model_name: str,
    model: Any = None,
) -> EvaluationReport:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import review_run

    run_path = prepare_review_input(pptx, brief, requirement, review_dir / "input")
    _clear_dir(review_dir / "review")
    requirements = requirements_from_brief(brief)
    previous = _use_model_endpoint(model)
    try:
        raw = await asyncio.to_thread(
            review_run,
            run_path,
            review_dir / "review",
            {"model": model_name, "cache_enabled": False},
            requirements=requirements or None,
        )
    finally:
        _restore_endpoint(previous)
    return report_from_review(raw, artifact_id, evaluation_id)


def _resume_draft(root: Path, rounds: int) -> tuple[BriefTurn, SkillResult, dict[str, Any]] | None:
    """Continue an existing deck when its last review never actually scored."""
    brief_path = root / "brief.json"
    task_path = root / "task.json"
    if not brief_path.is_file() or not task_path.is_file():
        return None
    try:
        task = json.loads(task_path.read_text(encoding="utf-8"))
        brief = parse_ppt_brief(brief_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(task, dict) or not _review_was_incomplete(root):
        return None
    artifact = task.get("current_artifact")
    if not isinstance(artifact, dict):
        return None
    try:
        record = ArtifactRecord.model_validate(artifact)
        pptx = resolve_artifact(root, record.file_uri)
    except (OSError, ValueError):
        return None
    if not pptx.is_file():
        return None
    task["max_iterations"] = rounds
    task["stop_reason"] = None
    task["status"] = "EVALUATE"
    current = SkillResult(
        request_id="flow-resume",
        status="success",
        artifact=record,
        execution=ExecutionReport(summary="继续评估已有初稿"),
    )
    return BriefTurn(brief=brief), current, task


def _review_was_incomplete(root: Path) -> bool:
    reports = sorted((root / "rounds").glob("*/evaluation_report.json")) if (root / "rounds").is_dir() else []
    if not reports:
        return False
    try:
        data = json.loads(reports[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and data.get("recommended_next_action") == "incomplete"


def _use_model_endpoint(model: Any) -> dict[str, str | None]:
    """Point the evaluator at the same key and base URL as the selected model."""
    client = getattr(model, "model_client_config", None)
    updates: dict[str, str] = {}
    key = str(getattr(client, "api_key", "") or "").strip()
    base = str(getattr(client, "api_base", "") or "").strip()
    if key:
        updates["OPENAI_API_KEY"] = key
    if base:
        updates["OPENAI_BASE_URL"] = base
    previous = {name: os.environ.get(name) for name in updates}
    os.environ.update(updates)
    return previous


def _restore_endpoint(previous: dict[str, str | None]) -> None:
    for name, old in previous.items():
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old


def _clear_dir(path: Path) -> None:
    """Remove a directory the evaluator insists on creating itself."""
    if path.exists():
        shutil.rmtree(path)


def _fresh_dir(path: Path) -> Path:
    """Replace a directory so a second run in the same workspace can write it."""
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def _task(rounds: int) -> dict[str, Any]:
    return {
        "task_id": f"ppt-rsi-{uuid4().hex[:8]}",
        "status": "INIT",
        "brief_id": "",
        "current_iteration": 0,
        "max_iterations": rounds,
        "current_artifact": None,
        "best_artifact_id": None,
        "latest_evaluation_id": None,
        "pending_edit_plan_id": None,
        "stop_reason": None,
    }


def _stop(
    root: Path,
    task: dict[str, Any],
    reason: str,
    *,
    artifact: SkillResult | None = None,
    brief: PptBrief | None = None,
) -> FlowResult:
    task["status"] = "STOPPED"
    task["stop_reason"] = reason
    _save(root, task)
    return FlowResult("STOPPED", reason, task, brief=brief, artifact=artifact)


def _save(root: Path, task: dict[str, Any]) -> None:
    (root / "task.json").write_text(json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _slide_texts(pptx: Path) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    with zipfile.ZipFile(pptx) as package:
        for name in package.namelist():
            match = _SLIDE_XML.search(name.replace("\\", "/"))
            if match is None:
                continue
            raw = package.read(name).decode("utf-8", errors="replace")
            parts = [html.unescape(item) for item in _TEXT.findall(raw)]
            found.append((int(match.group(1)), "\n".join(part for part in parts if part.strip())))
    found.sort(key=lambda item: item[0])
    if not found:
        raise ValueError("pptx has no slides")
    return found


def _page(number: int, text: str) -> str:
    body = html.escape(text.strip() or "（本页没有可提取的文字）")
    paragraphs = "".join(f"<p>{line}</p>" for line in body.splitlines() if line.strip())
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<title>slide {number}</title></head><body><main><h1>第 {number} 页</h1>{paragraphs}</main></body></html>"
    )


def _source(brief: PptBrief, requirement: str) -> str:
    lines = [f"# {brief.topic or '演示文稿'}", "", requirement.strip(), ""]
    if brief.hard_requirements:
        lines.append("## 硬性要求")
        lines.extend(f"- {item}" for item in brief.hard_requirements)
    return "\n".join(lines).strip() + "\n"


def _status_score(status: str) -> float:
    if status == "passed":
        return 100.0
    if status == "failed":
        return 60.0
    return 0.0


def _quality_issue(item: dict[str, Any], index: int) -> Issue:
    probe = str(item.get("probe_id") or "quality")
    return Issue(
        issue_id=str(item.get("issue_id") or f"{probe}-{index}"),
        category=probe,
        severity=_SEVERITY.get(str(item.get("severity") or ""), "medium"),
        affected_slides=_slides(item),
        description=_evidence_text(item.get("evidence")) or probe,
        evidence=_evidence_text(item.get("evidence")),
        suggestion=str(item.get("suggestion") or ""),
        status="open",
    )


def _instruction_issue(item: dict[str, Any]) -> Issue:
    return Issue(
        issue_id=str(item.get("issue_id") or item.get("requirement_id") or "instruction"),
        category=str(item.get("category") or "instruction"),
        severity="high" if item.get("blocking") else "medium",
        scope="global" if not _slides(item) else "slide",
        affected_slides=_slides(item),
        description=str(item.get("description") or item.get("requirement_id") or "指令未满足"),
        evidence=_evidence_text(item.get("evidence")),
        suggestion=str(item.get("suggestion") or ""),
        status="open",
    )


def _slides(item: dict[str, Any]) -> list[int]:
    evidence = item.get("evidence")
    raw = item.get("affected_slides")
    if not isinstance(raw, list) and isinstance(evidence, dict):
        raw = evidence.get("affected_slides")
    if not isinstance(raw, list):
        return []
    return [value for value in raw if isinstance(value, int) and value >= 1]


def _evidence_text(evidence: Any) -> str:
    if isinstance(evidence, dict):
        return str(evidence.get("description") or evidence.get("reason") or "").strip()
    return str(evidence or "").strip()


def _reply_text(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result or "").strip()
    output = result.get("output", result.get("content", ""))
    if isinstance(output, dict):
        output = output.get("output", output.get("content", ""))
    return output.strip() if isinstance(output, str) else str(output or "").strip()


def _interrupt_question(result: dict[str, Any]) -> str:
    questions: list[str] = []
    state = result.get("state") or []
    if isinstance(state, list):
        for item in state:
            payload = getattr(item, "payload", None)
            value = getattr(payload, "value", payload if payload is not None else item)
            found = value.get("questions") if isinstance(value, dict) else getattr(value, "questions", None)
            if not isinstance(found, list):
                continue
            for question in found:
                text = question.get("question") if isinstance(question, dict) else getattr(question, "question", "")
                if str(text).strip():
                    questions.append(str(text).strip())
    return "\n".join(questions) or "需要补充需求"


__all__ = [
    "BriefTurn",
    "FlowResult",
    "prepare_review_input",
    "report_from_review",
    "requirements_from_brief",
    "run_rounds",
]
