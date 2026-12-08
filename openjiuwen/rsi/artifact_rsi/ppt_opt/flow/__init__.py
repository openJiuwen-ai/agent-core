# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One requirement through brief, draft, evaluation, Edit Plan, and modify.

The public entry point owns lifecycle and budgets; helpers adapt evaluator inputs.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import shutil
import time
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.brief import PptTaskSpec, load_saved_brief
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import (
    Budget, BudgetExceeded, analysis_stage, budget_scope, current_budget, current_stop_event,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import APPROVED_CONTEXT_FILE, digest
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import grade
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.issue_tracking import (
    TRACKING_VERSION, compare_regressions, deduplicate_probe_issues, finding_key, merge_issues, verify_open,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.probe_inputs import PROBE_INPUT_VERSION
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import SLIDE_AUTHORING_RULES, page_files, pages_directory
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import bind_context, log_event, log_issues, task_entry
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import (
    EvaluationReport,
    Issue,
    IssueSeverity,
    OverallScore,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import (
    ArtifactRecord,
    ExecutionReport,
    SkillResult,
    UsageReport,
    resolve_artifact,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.readonly_recovery import (
    ReadonlyEditError, prepare_readonly_edit, readonly_edit_error, record_readonly_edit_failure,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import (
    TERMINAL,
    FlowConfig,
    advance_after_plan,
    advance_after_review,
    load_json,
    load_task,
    record_edit_result,
    task_lock,
    transition,
    write_json,
)

_SLIDE_XML = re.compile(r"(?:^|/)ppt/slides/slide(\d+)\.xml$")
_TEXT = re.compile(r"<a:t[^>]*>(.*?)</a:t>")
_SEVERITY: dict[str, IssueSeverity] = {"critical": "critical", "major": "high", "minor": "low"}
_DEFAULT_MODEL_NAME = "gpt-5.5"

if TYPE_CHECKING:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.host_skill import PptSkillMount


def resolve_model_name(model: Any = None, model_name: str | None = None) -> str:
    """Prefer the bound Model's provider id so evaluation uses the same key scope as generation."""
    for attr in ("model_config", "model_request_config"):
        cfg = getattr(model, attr, None) if model is not None else None
        name = str(getattr(cfg, "model_name", None) or "").strip()
        if name:
            return name
    explicit = str(model_name or "").strip()
    return explicit or _DEFAULT_MODEL_NAME


@dataclass
class BriefTurn:
    """One brief step. A question means the loop is waiting, not generating."""

    brief: PptTaskSpec | None = None
    question: str = ""


@dataclass
class FlowResult:
    """Where a K-round run stopped, and the artifact it last produced."""

    status: str
    stop_reason: str
    task: dict[str, Any]
    brief: PptTaskSpec | None = None
    question: str = ""
    artifact: SkillResult | None = None
    brief_revision: int = 0
    brief_deadline: float | None = None
    wait_reason: str | None = None
    artifact_reviewed: bool = False
    artifact_qualified: bool = False


@task_entry
async def run_rounds(
    requirement: str,
    *,
    workspace: str | Path,
    rounds: int = 5,
    model: Any = None,
    model_name: str | None = None,
    align_brief: Callable[..., Awaitable[BriefTurn]] | None = None,
    generate_deck: Callable[..., Awaitable[SkillResult]] | None = None,
    evaluate_deck: Callable[..., Awaitable[EvaluationReport]] | None = None,
    modify_deck: Callable[..., Awaitable[SkillResult]] | None = None,
    plan_deck: Callable[..., Awaitable[Any]] | None = None,
    outline_deck: Callable[..., Awaitable[None]] | None = None,
    content_deck: Callable[..., Awaitable[None]] | None = None,
    config: FlowConfig | None = None,
    materials: list[str] | None = None,
    templates: list[str] | None = None,
    readonly_resume: str | None = None,
    recover_interrupted: bool = False,
    failure_reason: str = "",
) -> FlowResult:
    """Advance a persistent task; return WAIT_USER until Brief confirmation."""
    model_name = resolve_model_name(model, model_name)
    if rounds < 1 or not requirement.strip():
        raise ValueError("requirement and positive rounds are required")
    root = Path(workspace).resolve()
    with task_lock(root):
        settings = config or FlowConfig()
        new_task = not (root / "task.json").exists()
        task = _new(requirement.strip(), rounds, settings) if new_task else load_task(root)
        if new_task:
            task["stage_analysis"] = True
        if readonly_resume is not None:
            prepare_readonly_edit(root, task, readonly_resume, failure_reason)
        bind_context(
            task_id=task.get("task_id"), iteration=task.get("current_iteration", 0), stage=task.get("status", "INIT")
        )
        log_event(
            "task.resume" if (root / "task.json").exists() else "task.created",
            "加载任务执行状态",
            status=task.get("status", "INIT"),
            max_iterations=task.get("max_iterations"),
            max_runtime_seconds=task.get("config", {}).get("max_runtime_seconds"),
        )
        if task.get("schema_version") != 2:
            old = task
            task = _new(requirement.strip(), rounds, settings)
            existing_rounds = [int(p.name) for p in (root / "rounds").glob("*") if p.name.isdigit()]
            task.update(
                current_artifact=old.get("current_artifact"),
                legacy_state=old,
                task_id=old.get("task_id") or task["task_id"],
                current_iteration=old.get("current_iteration", 0),
                review_offset=max(existing_rounds, default=0) - old.get("current_iteration", 0),
            )
            if (root / "brief.json").exists():
                brief = load_saved_brief((root / "brief.json").read_text(encoding="utf-8"))
                _candidate(root, task, brief, settings)
        from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.sources import source_files

        if materials:
            task["source_materials"] = source_files(materials, kind="material")
        if templates:
            task["source_templates"] = source_files(templates, kind="template")
        settings = FlowConfig.model_validate(task["config"]).model_copy(update={"max_tokens": None})
        task["config"] = settings.model_dump()
        write_json(root / "task.json", task)
        if recover_interrupted and task["status"] not in TERMINAL:
            _restore_confirmed_inputs(root, task)
        brief = (
            load_saved_brief((root / "brief.json").read_text(encoding="utf-8"))
            if (root / "brief.json").exists()
            else None
        )
        if task["status"] in TERMINAL:
            return _result(task, brief)
        budget = Budget(root / "budget")
        budget.initialize(None, settings.max_runtime_seconds, analyze=task.get("stage_analysis") is True)
        budget.recover(discard_uncheckpointed_time=recover_interrupted)
        budget.start()
        clock = asyncio.create_task(_checkpoint_runtime(budget)) if recover_interrupted else None
        recoverable_error = False
        with budget_scope(budget.directory, stop_event=Event() if recover_interrupted else None):
            try:
                _finish_publication(root)
                budget.check()
                if task["status"] == "INIT":
                    transition(root, task, "BRIEF_ALIGN")
                if task["status"] == "BRIEF_ALIGN":
                    with analysis_stage("brief"):
                        log_event("brief.align.start", "开始整理 Brief")
                        if align_brief is None:
                            from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import collect_questions

                            sheet = await collect_questions(
                                task["requirement"],
                                root,
                                model,
                                materials=list(task.get("source_materials") or []),
                                templates=list(task.get("source_templates") or []),
                            )
                            task.update(
                                brief_draft=sheet.spec.model_dump(),
                                brief_questions=[question.model_dump() for question in sheet.questions],
                                brief_revision=task["brief_revision"] + 1,
                                wait_reason="brief_questions",
                                question="请一次确认这些演示文稿需求",
                                brief_deadline=None,
                            )
                            transition(root, task, "WAIT_USER", "等待用户集中确认需求选项")
                            return _result(task, None)
                        context = task["requirement"]
                        if task.get("brief_feedback"):
                            context += "\n当前候选 Brief：" + (brief.model_dump_json() if brief else "无")
                            context += "\n用户补充/修改：" + "\n".join(
                                task.get("brief_feedback_history", [task["brief_feedback"]])
                            )
                        turn = await align_brief(context, root, model)
                        if turn.brief is None:
                            task.update(wait_reason="clarification", question=turn.question, brief_deadline=None)
                            transition(root, task, "WAIT_USER", "需要关键输入")
                            log_event("brief.clarification_required", "Brief 缺少关键输入，等待用户补充")
                            return _result(task, brief)
                        brief = turn.brief
                        if not brief.topic.strip():
                            task.update(
                                wait_reason="clarification",
                                question="需要一个明确的主题",
                                brief_deadline=None,
                            )
                            transition(root, task, "WAIT_USER", "需要关键输入")
                            return _result(task, brief)
                        _candidate(root, task, brief, settings)
                        return _result(task, brief)
                if task["status"] == "OUTLINE":
                    with analysis_stage("outline"):
                        await _outline_stage(root, task, model, outline_deck)
                    brief = load_saved_brief((root / "brief.json").read_text(encoding="utf-8"))
                    return _result(task, brief)
                if task["status"] == "CONTENT":
                    with analysis_stage("content"):
                        await _content_stage(root, task, model, content_deck)
                    brief = load_saved_brief((root / "brief.json").read_text(encoding="utf-8"))
                    return _result(task, brief)
                if task["status"] == "WAIT_USER":
                    if task.get("wait_reason") != "brief_confirmation":
                        return _result(task, brief)
                    if not task.get("brief_confirmation"):
                        if settings.brief_questionnaire_enabled:
                            return _result(task, brief)
                        if time.time() < task["brief_deadline"]:
                            return _result(task, brief)
                        task["brief_confirmation"] = {
                            "revision": task["brief_revision"],
                            "source": "timeout",
                            "at": time.time(),
                        }
                        log_event(
                            "brief.confirmed", "Brief 超时默认确认", revision=task["brief_revision"], source="timeout"
                        )
                    task.update(wait_reason=None, question="")
                    transition(root, task, "RENDER" if task.get("current_artifact") else "GENERATE")
                return await _run_optimization_stages(
                    root,
                    task,
                    brief,
                    settings,
                    budget,
                    model,
                    model_name,
                    _OptimizationSteps(generate_deck or _design, evaluate_deck or _evaluate, modify_deck, plan_deck),
                    recover_interrupted=recover_interrupted,
                )
            except BudgetExceeded as exc:
                log_event("task.budget_stop", "任务预算或终止条件触发", level="WARNING", reason=str(exc))
                transition(root, task, "STOPPED", str(exc))
                return _result(task, brief)
            except Exception as exc:
                log_event("task.error", "任务执行失败", level="ERROR", error=exc)
                if readonly_edit_error(root, task, exc):
                    recoverable_error = True
                    record_readonly_edit_failure(root, task)
                    raise ReadonlyEditError(str(exc)) from exc
                if task["status"] not in TERMINAL:
                    transition(root, task, "STOPPED", f"执行失败：{type(exc).__name__}: {exc}")
                return _result(task, brief)
            finally:
                if clock is not None:
                    clock.cancel()
                budget.pause()
                task["budget"] = budget.snapshot()
                if not recoverable_error:
                    write_json(root / "task.json", task)
                log_event("budget.summary", "任务消耗统计已保存", **task["budget"])


async def _checkpoint_runtime(budget: Budget) -> None:
    while True:
        await asyncio.sleep(3)
        budget.checkpoint_runtime()


def _restore_confirmed_inputs(root: Path, task: dict) -> None:
    brief = root / "brief.json"
    confirmation = task.get("brief_confirmation") or {}
    revision = confirmation.get("revision")
    if not brief.is_file() and isinstance(revision, int):
        saved = root / "briefs" / f"revision-{revision}.json"
        if saved.is_file():
            write_json(brief, load_saved_brief(saved.read_text(encoding="utf-8")).model_dump())
    for kind, field in (("outline", "slides"), ("content", "pages")):
        path = root / f"{kind}.json"
        confirmed = task.get(f"confirmed_{kind}") or {}
        if not path.is_file() and field in confirmed:
            write_json(path, {field: confirmed[field]})


def _artifact(record):
    if not record:
        return None
    return SkillResult(
        request_id="flow-resume",
        status="success",
        artifact=ArtifactRecord.model_validate(record),
        execution=ExecutionReport(summary="已持久化产物"),
    )


def _result(task, brief, question=""):
    selected = task.get("accepted_artifact") or task.get("best_artifact") or task.get("current_artifact")
    log_event(
        "flow.result",
        "本次调用结果",
        status=task["status"],
        reason=task.get("stop_reason"),
        wait_reason=task.get("wait_reason"),
        revision=task.get("brief_revision"),
        artifact_id=selected.get("artifact_id") if selected else None,
    )
    return FlowResult(
        task["status"],
        task.get("stop_reason") or "",
        task,
        brief=brief,
        question=question or task.get("question", ""),
        artifact=_artifact(selected),
        brief_revision=task.get("brief_revision", 0),
        brief_deadline=task.get("brief_deadline"),
        wait_reason=task.get("wait_reason"),
        artifact_reviewed=bool(selected and selected["artifact_id"] in task.get("versions", {})),
        artifact_qualified=bool(
            selected and task.get("versions", {}).get(selected["artifact_id"], {}).get("qualified")
        ),
    )


def _new(requirement, rounds, config):
    return dict(
        schema_version=2,
        task_id=f"ppt-rsi-{uuid4().hex[:8]}",
        status="INIT",
        requirement=requirement,
        config=config.model_dump(),
        current_iteration=0,
        max_iterations=rounds,
        current_artifact=None,
        best_artifact_id=None,
        best_artifact=None,
        latest_evaluation_id=None,
        pending_edit_plan_id=None,
        review_offset=0,
        brief_revision=0,
        brief_confirmation=None,
        versions={},
        history=[],
        stop_reason=None,
        low_gain_rounds=0,
        retries={},
    )


def _candidate(root, task, brief, settings):
    task["brief_revision"] += 1
    task.update(
        brief_confirmation=None,
        wait_reason="brief_confirmation",
        question="请确认或修改 Brief",
        brief_presented_at=time.time(),
        brief_deadline=time.time() + settings.brief_timeout_seconds,
    )
    write_json(root / "briefs" / f"revision-{task['brief_revision']}.json", brief.model_dump())
    write_json(root / "brief.json", brief.model_dump())
    transition(root, task, "WAIT_USER", f"等待 Brief 确认，{settings.brief_timeout_seconds:g} 秒无反馈默认继续")
    log_event("brief.completed", "候选 Brief 已完成", revision=task["brief_revision"], brief=brief.model_dump())
    log_event(
        "brief.confirmation_required",
        "已生成确认请求，等待调用方展示及用户确认",
        revision=task["brief_revision"],
        deadline=task["brief_deadline"],
    )


async def _call(root, task, settings, budget, stage, key, function, *args, artifact_id=None):
    """Retry only explicitly transient failures, with durable attempt limits."""
    while True:
        budget.check()
        bind_context(stage=stage)
        started = time.monotonic()
        log_event(stage.lower() + ".start", "阶段执行开始", attempt=task["retries"].get(key, 0) + 1)
        try:
            remaining = budget.snapshot()["max_runtime_seconds"] - budget.snapshot()["used_runtime_seconds"]
            kind = {"GENERATE": "generate", "EVALUATE": "evaluate", "PLAN": "modify", "EXECUTE": "modify"}[stage]
            source = artifact_id or (task.get("current_artifact") or {}).get("artifact_id")
            with analysis_stage(kind, iteration=task["current_iteration"], artifact_id=source) as measurement:
                result = await asyncio.wait_for(function(*args), timeout=max(0.001, remaining))
                artifact = getattr(result, "artifact", None)
                measurement["output_artifact_id"] = getattr(artifact, "artifact_id", None)
                measurement["result_status"] = getattr(result, "status", None)
            log_event(
                stage.lower() + ".end",
                "阶段执行结束",
                elapsed_seconds=time.monotonic() - started,
                status=getattr(result, "status", None),
                artifact_id=getattr(artifact, "artifact_id", None),
                file_uri=getattr(artifact, "file_uri", None),
            )
            return result
        except BudgetExceeded:
            raise
        except OSError as exc:
            log_event(
                stage.lower() + ".error",
                "阶段执行异常",
                level="ERROR",
                error=exc,
                elapsed_seconds=time.monotonic() - started,
            )
            if stage == "EXECUTE" and readonly_edit_error(root, task, exc):
                raise
            transition(root, task, "RECOVERY", str(exc))
            if isinstance(exc, TimeoutError) and stage in {"GENERATE", "EXECUTE"}:
                # Cancellation may leave a remote skill running. Never start a
                # duplicate side effect merely because its local wait timed out.
                raise
            count = task["retries"].get(key, 0)
            if count >= settings.max_retries:
                raise
            task["retries"][key] = count + 1
            log_event("stage.retry", "准备重试阶段", retry=task["retries"][key])
            transition(root, task, stage, "重试暂时性错误")
            if stage == "EVALUATE":
                values = list(args)
                values[3] = Path(values[3]).parent / f"retry-{uuid4().hex[:8]}"
                args = tuple(values)
        except Exception as exc:
            log_event(
                stage.lower() + ".error",
                "阶段执行失败",
                level="ERROR",
                error=exc,
                elapsed_seconds=time.monotonic() - started,
            )
            raise


@dataclass(frozen=True)
class _OptimizationSteps:
    generate: Callable[..., Awaitable[Any]]
    evaluate: Callable[..., Awaitable[Any]]
    modify: Callable[..., Awaitable[Any]] | None
    plan_deck: Callable[..., Awaitable[Any]] | None


async def _run_optimization_stages(
    root, task, brief, settings, budget, model, model_name, steps, *, recover_interrupted=False,
):
    generate, evaluate, modify, plan_deck = steps.generate, steps.evaluate, steps.modify, steps.plan_deck

    @lru_cache(maxsize=1)
    def skill_mount() -> PptSkillMount:
        from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.host_skill import resolve_ppt_skills

        return resolve_ppt_skills(settings.ppt_skills)

    if generate is _design:
        generate = partial(_design, skill_mount=skill_mount)
    if task.get("inflight"):
        operation = task["inflight"]
        index_path = root / "artifact_index.json"
        index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
        request_id = (
            "flow-generate" if task["inflight"] == "generate" else f"flow-modify-{task['current_iteration'] + 1}"
        )
        fence = task.get("inflight_index_size")
        runs = index.get("runs", [])
        if fence is not None and not 0 <= fence <= len(runs):
            raise ValueError("Invalid PPT artifact index checkpoint")
        committed = [
            item
            for item in runs[fence or 0:]
            if item.get("status") == "success"
            and (item.get("operation") == operation if fence is not None else item.get("request_id") == request_id)
        ]
        if len(committed) == 1 and (
            _readable_deck(root, committed[0]) if recover_interrupted
            else resolve_artifact(root, committed[0]["file_uri"]).is_file()
        ):
            item = committed[0]
            if operation == "modify":
                task["current_iteration"] += 1
            task.update(
                current_artifact={key: item[key] for key in ("artifact_id", "version", "file_uri")},
                inflight=None, inflight_index_size=None, pending_edit_plan_id=None, wait_reason=None, question="",
            )
            transition(root, task, "RENDER", "复用已提交的演示文稿", recovered=True)
        elif recover_interrupted and len(committed) <= 1:
            task.update(inflight=None, inflight_index_size=None)
            target = "GENERATE" if operation == "generate" else "RENDER"
            transition(root, task, target, "重新执行中断的阶段", recovered=True)
        else:
            transition(root, task, "STOPPED", "上次调用结果不明，保留产物，请核验后创建恢复任务")
            return _result(task, brief)
    if recover_interrupted and task.get("current_artifact") and not _readable_deck(root, task["current_artifact"]):
        _restore_missing_deck(root, task)
    if task["status"] == "GENERATE":
        task["inflight"] = "generate"
        task["inflight_index_size"] = _artifact_index_size(root)
        write_json(root / "task.json", task)
        draft = await _call(root, task, settings, budget, "GENERATE", "generate", generate, brief, root, model)
        if draft.status != "success" or draft.artifact is None:
            transition(root, task, "STOPPED", f"初稿生成失败：{draft.execution.summary}")
            return _result(task, brief)
        task.update(current_artifact=draft.artifact.model_dump(), inflight=None, inflight_index_size=None)
        transition(root, task, "RENDER")
    while True:
        budget.check()
        iteration = task["current_iteration"]
        record = task["current_artifact"]
        artifact_id = record["artifact_id"]
        bind_context(iteration=iteration, artifact_id=artifact_id, evaluation_id=None)
        pptx = resolve_artifact(root, record["file_uri"])
        review_dir = root / "rounds" / str(task.get("review_offset", 0) + iteration + 1)
        report_path = review_dir / "evaluation_report.json"
        if evaluate is _evaluate:
            record, report = await _tracked_round(
                root, task, brief, settings, budget, model, model_name, review_dir, record,
                recover_interrupted=recover_interrupted,
            )
            artifact_id = record["artifact_id"]
            pptx = resolve_artifact(root, record["file_uri"])
            bind_context(artifact_id=artifact_id)
        else:
            report = _read_round_report(report_path)
        if report is not None and report.artifact_id != artifact_id:
            if not recover_interrupted:
                raise ValueError("评估报告与当前版本不匹配")
            report = None
        if report is not None:
            if evaluate is not _evaluate:
                log_event("evaluation.reused", "复用已保存的评估报告", report_path=str(report_path))
            if task["status"] not in {"DECIDE", "PLAN"}:
                transition(root, task, "RECOVERY", "复用已提交报告")
                transition(root, task, "DECIDE")
        else:
            if task["status"] != "RENDER":
                transition(root, task, "RECOVERY", "恢复评估")
                transition(root, task, "RENDER")
            transition(root, task, "EVALUATE")
            attempt = task.get("evaluation_attempt", 0)
            # Every evaluation attempt gets a fresh directory; no destructive cleanup.
            attempt_dir = review_dir if not review_dir.exists() else review_dir / f"attempt-{attempt}-{uuid4().hex[:8]}"
            report = await _call(
                root,
                task,
                settings,
                budget,
                "EVALUATE",
                f"eval-{iteration}",
                evaluate,
                pptx,
                brief,
                task["requirement"],
                attempt_dir,
                artifact_id,
                f"eval-{artifact_id}-r{iteration + 1}",
                model_name,
                model,
            )
            write_json(report_path, report.model_dump())
            transition(root, task, "DECIDE")
        task["latest_evaluation_id"] = report.evaluation_id
        bind_context(evaluation_id=report.evaluation_id)
        log_event(
            "evaluation.result",
            "评估报告已保存",
            report_path=str(report_path),
            coverage_complete=report.coverage_complete,
            ready_for_delivery=report.delivery_ready,
        )
        log_issues(report.model_dump(), report_path=report_path)
        _record_review(task, record, report, settings)
        from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.issue_list import update_issue_list

        carried = update_issue_list(root, report, turn=iteration + 1)
        if task.get("regression_feedback") or task.get("content_blocked_slides"):
            carried = {**carried, "regression_feedback": task.get("regression_feedback", []),
                       "layout_only_slides": task.get("content_blocked_slides", [])}
        write_json(review_dir / "issue_list.json", carried)
        write_json(root / "task.json", task)
        advance_after_review(root, task, settings, qualified=_passed(report, settings), check_budget=budget.check)
        if task["status"] in TERMINAL:
            return _result(task, brief)
        if recover_interrupted:
            task["edit_checkpoint"] = {"artifact": record, "iteration": iteration}
        finished = None
        saved_plan = None
        if recover_interrupted and task.get("pending_edit_plan_id"):
            from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import load_edit_plan

            try:
                candidate_plan = load_edit_plan(review_dir / "edit_plan.json")
                if candidate_plan.plan_id == task["pending_edit_plan_id"] and candidate_plan.base_artifact_id == artifact_id:
                    saved_plan = candidate_plan
            except (OSError, ValueError):
                pass
        if plan_deck is None:
            task["inflight"] = "modify"
            task["inflight_index_size"] = _artifact_index_size(root)
            write_json(root / "task.json", task)
            finished = await _call(
                root, task, settings, budget, "EXECUTE", f"modify-{iteration}",
                partial(_edit_round, skill_mount=skill_mount), root, report, review_dir, pptx, model,
            )
            plan = finished.plan
        elif saved_plan is not None:
            plan = saved_plan
        else:
            plan = await _call(
                root, task, settings, budget, "PLAN", f"plan-{iteration}",
                plan_deck, root, report, review_dir, pptx, model,
            )
        log_event(
            "plan.created",
            "已生成修改计划",
            plan_id=plan.plan_id,
            edit_count=len(plan.edits),
            target_slides=[edit.target.slide for edit in plan.edits],
            plan_path=str(review_dir / "edit_plan.json") if plan.edits else None,
        )
        if plan.edits:
            write_json(review_dir / "edit_plan.json", plan.model_dump())
            task["pending_edit_plan_id"] = plan.plan_id
            if evaluate is _evaluate:
                targets = {item.target.slide for item in plan.edits}
                task["pending_target_slides"] = (
                    [number for number, _ in _slide_texts(pptx)] if None in targets else sorted(targets)
                )
        advance_after_plan(root, task, has_edits=bool(plan.edits))
        if task["status"] in TERMINAL:
            return _result(task, brief)
        task["inflight"] = "modify"
        if finished is None:
            task["inflight_index_size"] = _artifact_index_size(root)
        write_json(root / "task.json", task)
        if finished is not None:
            revised = finished.result
        elif modify is None:
            revised = await _call(
                root, task, settings, budget, "EXECUTE", f"modify-{iteration}",
                partial(_edit_stage, skill_mount=skill_mount), root, plan, pptx, review_dir, model,
            )
        else:
            revised = await _call(
                root,
                task,
                settings,
                budget,
                "EXECUTE",
                f"modify-{iteration}",
                modify,
                plan,
                pptx,
                root,
                f"flow-modify-{iteration + 1}",
                model,
            )
        record_edit_result(root, task, revised)
        if task["status"] in TERMINAL:
            return _result(task, brief)
        from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.issue_list import note_repair

        noted = note_repair(root, review_dir / "repair_status.json")
        if noted is not None:
            write_json(review_dir / "issue_list.json", {**carried, "issues": noted["issues"]})
        transition(root, task, "RENDER")


def _readable_deck(root: Path, record: dict) -> bool:
    try:
        with zipfile.ZipFile(resolve_artifact(root, record["file_uri"])) as archive:
            return "ppt/presentation.xml" in archive.namelist()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return False


def _restore_missing_deck(root: Path, task: dict) -> None:
    previous = task.get("edit_checkpoint") or {}
    artifact = previous.get("artifact")
    task.update(inflight=None, inflight_index_size=None, pending_edit_plan_id=None, pending_target_slides=[])
    if not artifact or not _readable_deck(root, artifact):
        offset = task.get("review_offset", 0)
        rounds = sorted(
            (path for path in (root / "rounds").glob("*") if path.name.isdigit()),
            key=lambda path: int(path.name), reverse=True,
        )
        for directory in rounds:
            iteration = int(directory.name) - 1 - offset
            if not 0 <= iteration < task["current_iteration"]:
                continue
            report = _read_round_report(directory / "evaluation_report.json")
            if report is None:
                continue
            candidate = (task.get("versions") or {}).get(report.artifact_id, {}).get("artifact")
            if candidate and _readable_deck(root, candidate):
                previous = {"artifact": candidate, "iteration": iteration}
                artifact = candidate
                break
    if artifact and _readable_deck(root, artifact):
        task.update(current_artifact=artifact, current_iteration=previous["iteration"], edit_checkpoint=None)
        if task.get("accepted_artifact") and not _readable_deck(root, task["accepted_artifact"]):
            task.update(accepted_artifact=None, accepted_report_path=None)
        transition(root, task, "RENDER", "回到最近的有效演示文稿", recovered=True)
        return
    task.update(
        current_artifact=None, accepted_artifact=None, accepted_report_path=None,
        last_trial_report=None, last_review=None, best_artifact=None, best_artifact_id=None,
        low_gain_rounds=0, edit_checkpoint=None,
        review_offset=max((int(path.name) for path in (root / "rounds").glob("*") if path.name.isdigit()), default=0)
        - task["current_iteration"],
    )
    transition(root, task, "GENERATE", "从已确认的需求重新生成", recovered=True)


def _artifact_index_size(root: Path) -> int:
    if not (root / "artifact_index.json").exists():
        return 0
    return len(load_json(root, "artifact_index.json")["runs"])


def _read_round_report(path: Path) -> EvaluationReport | None:
    try:
        return EvaluationReport.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _accepted_report(root: Path, task: dict, round_dir: Path, artifact_id: str) -> EvaluationReport | None:
    saved = task.get("accepted_report_path")
    if saved:
        accepted = task.get("accepted_artifact") or {}
        report = _read_round_report(root / saved)
        if report is None or report.artifact_id != accepted.get("artifact_id"):
            raise ValueError("无法读取已接受版本的评估基线，保留此前的问题清单")
        return report
    previous = (task.get("last_review") or {}).get("artifact", {}).get("artifact_id")
    if previous:
        prior_dir = round_dir if previous == artifact_id else round_dir.parent / str(int(round_dir.name) - 1)
        report = _read_round_report(prior_dir / "evaluation_report.json")
        if report and report.artifact_id == previous:
            issue_path = root / "issue_list.json"
            if report.tracking_version is None and issue_path.is_file():
                legacy = json.loads(issue_path.read_text(encoding="utf-8"))
                if legacy.get("evaluation_id") == report.evaluation_id:
                    report.issues = [Issue.model_validate(item) for item in legacy.get("issues", [])]
            task["accepted_artifact"] = task["last_review"]["artifact"]
            return report
    return None


async def _tracked_round(
    root, task, brief, settings, budget, model, model_name, directory, candidate, *, recover_interrupted=False,
):
    """Select an evaluated candidate before committing the official issue list."""
    approved_context = {
        name: task[f"confirmed_{name}"] for name in ("outline", "content") if task.get(f"confirmed_{name}")
    }
    coverage_reference_sha256 = digest(_review_reference(task["requirement"], brief, approved_context))
    report_path = directory / "evaluation_report.json"
    decision_path = directory / "selection.json"
    if decision_path.is_file():
        decision = json.loads(decision_path.read_text(encoding="utf-8"))
        if (
            decision.get("probe_input_version") == PROBE_INPUT_VERSION
            and decision.get("coverage_reference_sha256") == coverage_reference_sha256
        ):
            report = _read_round_report(root / decision["report"])
            if report is not None and report.artifact_id == decision["artifact"]["artifact_id"] and (
                not recover_interrupted or _readable_deck(root, decision["artifact"])
            ):
                return _apply_selection(root, task, report_path, decision, report)
            if not recover_interrupted:
                raise ValueError("已保存的评估决策与报告不匹配")

    candidate_id = candidate["artifact_id"]
    try:
        baseline = _accepted_report(root, task, directory, candidate_id)
    except ValueError:
        if not recover_interrupted:
            raise
        baseline = None
    cache_location = task.get("last_trial_report")
    cache = (_read_round_report(root / cache_location) if cache_location else None) or baseline
    revision = task.get("brief_revision", 0)
    probe_path = root / grade.probe_location(revision)

    async def assess(artifact, prior_cache):
        artifact_id = artifact["artifact_id"]
        trial = directory / "trials" / artifact_id / "evaluation_report.json"
        report = _read_round_report(trial)
        scoring_identity = grade.scoring_identity(
            grade.probe_hash(probe_path), coverage_reference_sha256=coverage_reference_sha256,
        )
        report_matches = report and report.tracking_version == TRACKING_VERSION and report.artifact_id == artifact_id
        bench_complete = report_matches and report.ppt_bench and report.ppt_bench.status == "complete"
        scoring_matches = bench_complete and scoring_identity and report.scoring_identity == scoring_identity
        if scoring_matches and getattr(report.ppt_bench, "deduplication_status", None) != "failed":
            return report, trial
        attempt = trial.parent / f"attempt-{uuid4().hex[:8]}"
        report = await _call(
            root, task, settings, budget, "EVALUATE", f"eval-{task['current_iteration']}-{artifact_id}",
            partial(
                _evaluate, baseline=baseline, cache=prior_cache, workspace=root, brief_revision=revision,
                quality_target=settings.quality_target if settings else None,
                approved_context=approved_context,
            ),
            resolve_artifact(root, artifact["file_uri"]),
            brief,
            task["requirement"],
            attempt,
            artifact_id,
            f"eval-{artifact_id}-r{directory.name}",
            model_name,
            model,
            artifact_id=artifact_id,
        )
        write_json(trial, report.model_dump())
        return report, trial

    if task["status"] != "EVALUATE":
        if task["status"] != "RENDER":
            transition(root, task, "RECOVERY", "恢复评估")
            transition(root, task, "RENDER")
        transition(root, task, "EVALUATE")
    result, trial = await assess(candidate, cache)
    latest_trial = trial
    accepted, accepted_report, accepted_trial = candidate, result, trial
    blocked = set(task.get("content_blocked_slides", []))
    feedback = []
    base_artifact = task.get("accepted_artifact")
    changed_candidate = baseline and base_artifact and candidate_id != baseline.artifact_id
    if changed_candidate and not result.regression_check.passed:
        feedback = list(result.regression_check.regressions) or ["候选版本出现新的退步"]
        rollback = set(result.regression_slides)
        targets = set(task.get("pending_target_slides", []))
        accepted, accepted_report = base_artifact, baseline
        if result.coverage_complete and rollback and rollback < targets:
            with analysis_stage("modify", iteration=task["current_iteration"], artifact_id=candidate_id) as measurement:
                repaired = await _try_restore(root, budget, directory.name, candidate, base_artifact, sorted(rollback))
                measurement["output_artifact_id"] = (repaired or {}).get("artifact_id")
                if repaired is None:
                    measurement["result_status"] = "failed"
            if repaired:
                recheck, latest_trial = await assess(repaired, result)
                if recheck.coverage_complete and recheck.regression_check.passed:
                    accepted, accepted_report, accepted_trial = repaired, recheck, latest_trial
                else:
                    feedback.extend(recheck.regression_check.regressions or ["逐页回退后复验未通过"])
        blocked_targets = rollback & targets
        for issue in result.issues:
            if not issue.confirmed or issue.change not in {"new", "reopened"} or issue.category.startswith("spatial."):
                continue
            if len(issue.affected_slides) == 1 and issue.affected_slides[0] in blocked_targets:
                blocked.add(issue.affected_slides[0])
        log_event(
            "artifact.rollback",
            "候选版本未通过回归验收",
            candidate_id=candidate_id,
            selected_id=accepted["artifact_id"],
            restored_slides=sorted(rollback) if accepted != base_artifact else [],
            reasons=feedback,
        )
    has_bench = accepted_report is baseline and result.ppt_bench
    if has_bench and (not baseline.ppt_bench or baseline.scoring_identity != result.scoring_identity):
        accepted_report, accepted_trial = await assess(accepted, baseline)
    elif accepted_report is baseline:
        accepted_report = baseline.model_copy(update={
            "evaluation_id": f"eval-{baseline.artifact_id}-r{directory.name}",
            "tracking_version": TRACKING_VERSION,
            "issues": [issue.model_copy(update={"change": None}) for issue in baseline.issues],
        })
        accepted_trial = directory / "retained_report.json"
        write_json(accepted_trial, accepted_report.model_dump())
    decision = {
        "artifact": accepted, "report": accepted_trial.relative_to(root).as_posix(),
        "coverage_reference_sha256": coverage_reference_sha256,
        "probe_input_version": PROBE_INPUT_VERSION,
        "last_trial_report": latest_trial.relative_to(root).as_posix(),
        "content_blocked_slides": sorted(blocked), "regression_feedback": feedback,
    }
    budget.check()
    write_json(decision_path, decision)
    return _apply_selection(root, task, report_path, decision, accepted_report)


def _apply_selection(root, task, report_path, decision, report):
    write_json(report_path, report.model_dump())
    task.update(
        current_artifact=decision["artifact"], accepted_artifact=decision["artifact"],
        accepted_report_path=decision["report"], last_trial_report=decision["last_trial_report"],
        content_blocked_slides=decision["content_blocked_slides"], regression_feedback=decision["regression_feedback"],
    )
    if task["status"] == "EVALUATE":
        transition(root, task, "DECIDE")
    return decision["artifact"], report


async def _try_restore(root, budget, round_number, candidate, baseline, slides):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.rollback import restore_html_pages

    budget.check()
    timing = budget.snapshot()
    try:
        return await asyncio.wait_for(
            restore_html_pages(root, resolve_artifact(root, candidate["file_uri"]),
                               resolve_artifact(root, baseline["file_uri"]), slides, f"flow-restore-{round_number}"),
            timeout=max(0.001, timing["max_runtime_seconds"] - timing["used_runtime_seconds"]),
        )
    except BudgetExceeded:
        raise
    except Exception as exc:
        log_event("artifact.rollback_fallback", "无法安全完成逐页回退，保留原版本", error=exc)
        return None


def _passed(report, settings):
    score = report.comparison_score
    return (
        report.coverage_complete
        and report.delivery_ready
        and report.regression_check.passed
        and all(item.status == "pass" for item in report.hard_constraints)
        and not any(
            item.status in {"open", "regressed"} and item.severity in {"critical", "high"} for item in report.issues
        )
        and score is not None
        and score >= settings.quality_target
    )


def _record_review(task, record, report, settings):
    versions = task.setdefault("versions", {})
    existing = versions.get(report.artifact_id)
    scoring_sha256 = report.scoring_identity
    tracking_matches = existing and (
        report.tracking_version is None or existing.get("tracking_version") == report.tracking_version
    )
    coverage_matches = tracking_matches and (
        report.visual_coverage_complete is None or existing.get("visual_coverage_complete") is not None
    )
    if coverage_matches and (
        _scoring_sha256(existing) == scoring_sha256 and existing.get("score_is_measured") == report.score_is_measured
    ):
        return
    issues = sorted(
        {
            item.issue_id if report.tracking_version is not None else
            json.dumps([item.category, sorted(item.affected_slides), item.description], ensure_ascii=False)
            for item in report.issues
            if item.status in {"open", "regressed"}
        }
    )
    hard = [item.requirement_id for item in report.hard_constraints if item.status != "pass"]
    signature = sorted(issues + [f"hard:{item}" for item in hard])
    score = report.comparison_score
    measured = report.score_is_measured and score is not None
    qualified = _passed(report, settings)
    entry = dict(
        artifact=record,
        evaluation_id=report.evaluation_id,
        score=score,
        score_is_measured=measured,
        scoring_sha256=scoring_sha256,
        signature=signature,
        coverage_complete=report.coverage_complete,
        visual_coverage_complete=report.visual_coverage_complete,
        tracking_version=report.tracking_version,
        qualified=qualified,
        rank=[
            int(report.coverage_complete),
            int(not hard and report.regression_check.passed),
            int(qualified),
            score if measured else -len(signature),
            -len(signature),
        ],
    )
    previous = task.get("last_review")
    new_evaluation = previous and previous.get("evaluation_id") != entry["evaluation_id"]
    if new_evaluation and (report.coverage_complete and previous["coverage_complete"]):
        gain = (
            entry["score"] - previous["score"] >= settings.minimum_improvement
            if _comparable_scores(entry, previous)
            else set(signature) < set(previous["signature"])
        )
        task["low_gain_rounds"] = 0 if gain else task["low_gain_rounds"] + 1
    task["last_review"] = entry
    versions[report.artifact_id] = entry
    best = task.get("best_artifact_id")
    if (
        report.visual_coverage_complete is not None
        and best
        and not versions[best].get("visual_coverage_complete")
    ):
        best = None
        task.update(best_artifact_id=None, best_artifact=None)
    same_or_missing_best = best is None or best == report.artifact_id
    if report.coverage_complete and (same_or_missing_best or _better_review(entry, versions[best])):
        task.update(best_artifact_id=report.artifact_id, best_artifact=record)
        log_event(
            "artifact.best_updated",
            "最佳版本已更新",
            previous_artifact_id=best,
            artifact_id=report.artifact_id,
            qualified=entry["qualified"],
        )


def _scoring_sha256(review):
    return review.get("scoring_sha256", review.get("rubric_sha256"))


def _comparable_scores(first, second):
    return (
        first["score_is_measured"] and second["score_is_measured"]
        and _scoring_sha256(first) == _scoring_sha256(second)
    )


def _better_review(candidate, current):
    if _comparable_scores(candidate, current) or not (_scoring_sha256(candidate) or _scoring_sha256(current)):
        return candidate["rank"] > current["rank"]
    return (*candidate["rank"][:2], -len(candidate["signature"])) > (
        *current["rank"][:2], -len(current["signature"]),
    )


def _review_reference(requirement, brief, approved_context):
    return {
        **(approved_context or {}),
        "requirement": requirement,
        "brief": brief.model_dump(mode="json") if brief is not None else {},
    }


def prepare_review_input(
    pptx: Path, brief: PptTaskSpec, requirement: str, run_path: Path, *, approved_context: dict | None = None,
) -> Path:
    """Write the deck inventory and source context for the HTML review."""
    run_path.mkdir(parents=True, exist_ok=True)
    slides = _slide_texts(pptx)
    blueprint_slides = []
    for number, text in slides:
        proposition = text.splitlines()[0].strip() if text.strip() else "本页"
        blueprint_slides.append({"slide_id": number, "role": "body", "primary_proposition": proposition[:200]})
    if not page_files(pages_directory(pptx)):
        code = _fresh_dir(run_path / "slide_code")
        for number, text in slides:
            (code / f"slide_{number:02d}.html").write_text(_fallback_page(number, text), encoding="utf-8")
    source = _fresh_dir(run_path / "source_pack")
    (source / "paper_full.md").write_text(_source(brief, requirement), encoding="utf-8")
    write_json(source / APPROVED_CONTEXT_FILE, _review_reference(requirement, brief, approved_context))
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


def report_from_review(payload: dict[str, Any], artifact_id: str, evaluation_id: str) -> EvaluationReport:
    """Map one review_run payload onto the report carried into the issue list."""
    status = str(payload.get("status") or "incomplete")
    score = _status_score(status)
    issues = [_quality_issue(item, index) for index, item in enumerate(payload.get("issues") or [], start=1)]
    return EvaluationReport(
        evaluation_id=evaluation_id,
        artifact_id=artifact_id,
        overall=OverallScore(
            instruction_following=score,
            presentation_quality=score,
            total_score=score,
            ready_for_delivery=payload.get("status") == "passed",
        ),
        issues=issues,
        coverage_complete=payload.get("coverage_complete", payload.get("status") != "incomplete"),
        score_is_measured=False,
        recommended_next_action=str(payload.get("status") or ""),
    )


async def _outline_stage(root: Path, task: dict, model: Any, outline_deck) -> None:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import load_outline_document, present_outline

    path = root / "outline.json"
    checkpoint = root / "checkpoints" / f"outline-{task['brief_revision']}.json"
    if not checkpoint.is_file():
        if outline_deck is not None:
            await outline_deck(root, model)
            source = path
        else:
            source = _attempt_directory(root) / path.name
            await _invoke_outline(root, source, model)
        write_json(checkpoint, load_outline_document(source))
    write_json(path, load_outline_document(checkpoint))
    present_outline(root, task, path)


async def _content_stage(root: Path, task: dict, model: Any, content_deck) -> None:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import load_content_document, present_content

    path = root / "content.json"
    checkpoint = root / "checkpoints" / f"content-{task['brief_revision']}.json"
    if not checkpoint.is_file():
        if content_deck is not None:
            await content_deck(root, model)
            source = path
        else:
            source = _attempt_directory(root) / path.name
            await _invoke_content(root, source, model)
        write_json(checkpoint, load_content_document(source))
    write_json(path, load_content_document(checkpoint))
    present_content(root, task, path)


def _attempt_directory(root: Path) -> Path:
    path = root / "attempts" / uuid4().hex
    path.mkdir(parents=True)
    return path


_HTML_FORMAT = (
    "正确格式：在产物目录根下写从 page-1.pptx.html 起连续编号、非空的完整 HTML。"
    "不要放进子目录，不要用别的文件名，也不要留下空白或命名不规范的 page-*.pptx.html。\n"
    + SLIDE_AUTHORING_RULES
)
_PLAN_FORMAT = (
    "正确格式：用 write_file 把修改计划写成 JSON，写到原来的计划文件。不要把正文写进回复。"
    "必须包含 plan_id、base_artifact_id、optimization_scope（local 或 global）、"
    "execution_mode（modify_existing）、edits。"
    "每条修改包含 edit_id、target.slide（页码或 null）、action、instruction、"
    "至少一条 acceptance_criteria、priority、source_issue_ids。不要增加未定义字段。"
    "跨页要用的色值和字号写进每条 instruction 的正文，不要新增字段。"
)
_STATUS_FORMAT = (
    "修复情况写成 JSON：包含 plan_id 和 items。"
    "每一项包含 issue_id、status、note。status 只能是 fixed 或 unresolved。"
    "计划里的每个问题编号都要有一条。"
    "只有验收通过并留下修改稿的问题写成 fixed。放回原页的写成 unresolved。"
)


async def _invoke_outline(root: Path, path: Path, model: Any) -> None:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.outline import build_outline_instruction, create_ppt_outline_agent
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair import file_text, invoke_until_valid
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import _OUTLINE_FORMAT, load_outline_document

    if model is None:
        raise RuntimeError("没有可执行的模型")
    agent = create_ppt_outline_agent(workspace=path.parent / "outline-agent", model=model)
    await invoke_until_valid(
        agent=agent,
        query=build_outline_instruction(brief_path=root / "brief.json", output_path=path),
        workspace=root,
        conversation_id="ppt-outline",
        validate=lambda _result: load_outline_document(path),
        format_hint=_OUTLINE_FORMAT,
        preview=lambda _result: file_text(path),
    )


async def _invoke_content(root: Path, path: Path, model: Any) -> None:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.content import build_content_instruction, create_ppt_content_agent
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair import file_text, invoke_until_valid
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import _CONTENT_FORMAT, load_content_document

    if model is None:
        raise RuntimeError("没有可执行的模型")
    agent = create_ppt_content_agent(workspace=path.parent / "content-agent", model=model)
    await invoke_until_valid(
        agent=agent,
        query=build_content_instruction(
            outline_path=root / "outline.json",
            brief_path=root / "brief.json",
            output_path=path,
        ),
        workspace=root,
        conversation_id="ppt-content",
        validate=lambda _result: load_content_document(path),
        format_hint=_CONTENT_FORMAT,
        preview=lambda _result: file_text(path),
    )


async def _design(
    brief: PptTaskSpec, workspace: Path, model: Any, *, skill_mount: Callable[[], PptSkillMount] | None = None
) -> SkillResult:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.design import build_design_instruction, create_ppt_design_agent

    root = Path(workspace)
    attempt = _attempt_directory(root)
    pages = attempt / "design-pages"
    pages.mkdir()
    if model is None:
        return _failed_result("flow-generate", "没有可执行的模型")
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair import file_text, invoke_until_valid, require_html_pages

    agent = create_ppt_design_agent(
        workspace=attempt / "design-agent", model=model, skill_mount=skill_mount() if skill_mount else None,
    )

    async def _validate(_result: Any) -> SkillResult:
        require_html_pages(pages)
        return await _publish_pages(
            root, pages, "flow-generate", "generate", "设计稿已导出", retry_render_error=True,
        )

    def _preview(_result: Any) -> str:
        names = sorted(path.name for path in pages.glob("page-*.pptx.html"))
        bodies = [file_text(pages / name) for name in names]
        return "\n".join(names + bodies)

    return await invoke_until_valid(
        agent=agent,
        query=build_design_instruction(
            brief_path=root / "brief.json",
            outline_path=root / "outline.json",
            content_path=root / "content.json",
            output_dir=pages,
        ),
        workspace=root,
        conversation_id="ppt-design",
        validate=_validate,
        format_hint=_HTML_FORMAT,
        preview=_preview,
    )


async def _invoke_edit_until_valid(invoke, *, agent, **kwargs):
    from openjiuwen.harness.tools.subagent._control_registry import release_all_subagent_controls

    try:
        return await invoke(agent=agent, **kwargs)
    finally:
        await release_all_subagent_controls(agent, reason="ppt_edit_finished")


class _EditRoundResult:
    """Plan plus the published repair from the one edit conversation."""

    def __init__(self, plan: Any, result: SkillResult | None) -> None:
        self.plan = plan
        self.result = result

    @property
    def status(self) -> str | None:
        return None if self.result is None else self.result.status

    @property
    def artifact(self) -> Any:
        return None if self.result is None else self.result.artifact


async def _edit_round(
    root: Path, report: EvaluationReport, review_dir: Path, pptx: Path, model: Any, *,
    skill_mount: Callable[[], PptSkillMount] | None = None,
):
    """One conversation: write the plan, dispatch pages, accept them, then publish."""
    from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.edit import (
        build_edit_instruction,
        create_ppt_edit_agent,
        plan_sources,
    )
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.edit_rubrics import write_edit_rubrics
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair import (
        file_text,
        invoke_until_valid,
        require_html_pages,
        require_repair_status,
    )
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import load_edit_plan

    if model is None:
        raise RuntimeError("没有可执行的模型")
    issue_path = review_dir / "issue_list.json"
    attempt = _attempt_directory(root)
    plan_path = attempt / "edit_plan.json"
    rubric_path = review_dir / "edit_rubrics.json"
    status_path = attempt / "repair_status.json"
    write_edit_rubrics(rubric_path, report, root)
    if not issue_path.is_file():
        from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.issue_list import update_issue_list

        canonical = root / "issue_list.json"
        carried = (
            json.loads(canonical.read_text(encoding="utf-8"))
            if canonical.is_file()
            else update_issue_list(root, report, turn=1)
        )
        write_json(issue_path, carried)
    pages = pptx.with_suffix("") / "pages"
    artifact = pages if pages.is_dir() else pptx
    repaired = attempt / "repaired-pages"
    repaired.mkdir()
    agent = create_ppt_edit_agent(
        workspace=attempt / "edit-agent", model=model, skill_mount=skill_mount() if skill_mount else None,
    )

    def _check(_result: Any) -> Any:
        plan = load_edit_plan(plan_path)
        if not plan.edits:
            return plan
        errors: list[str] = []
        try:
            require_html_pages(repaired)
        except ValueError as exc:
            errors.append(str(exc))
        issue_ids = set(plan.source_issue_ids)
        for edit in plan.edits:
            issue_ids.update(edit.source_issue_ids)
        try:
            require_repair_status(status_path, issue_ids)
        except ValueError as exc:
            errors.append(str(exc))
        if errors:
            raise ValueError("；".join(errors))
        return plan

    def _preview(_result: Any) -> str:
        names = sorted(path.name for path in repaired.glob("page-*.pptx.html"))
        return "\n".join([file_text(plan_path), *names, file_text(status_path)])

    plan = await _invoke_edit_until_valid(
        invoke_until_valid,
        agent=agent,
        query=build_edit_instruction(
            issue_list_path=issue_path,
            artifact_path=artifact,
            plan_path=plan_path,
            output_dir=repaired,
            status_path=status_path,
            rubric_path=rubric_path,
            **plan_sources(root, artifact),
        ),
        workspace=root,
        conversation_id="ppt-edit",
        validate=_check,
        format_hint=_PLAN_FORMAT + _HTML_FORMAT + _STATUS_FORMAT,
        preview=_preview,
    )
    if not plan.edits:
        return _EditRoundResult(plan, None)
    write_json(review_dir / "edit_plan.json", plan.model_dump())
    write_json(review_dir / "repair_status.json", load_json(attempt, "repair_status.json"))
    published = await _publish_pages(
        root, repaired, f"flow-modify-{plan.plan_id}", "modify", "修复稿已导出", plan.plan_id,
    )
    return _EditRoundResult(plan, published)


async def _edit_stage(
    root: Path, plan, pptx: Path, review_dir: Path, model: Any, *,
    skill_mount: Callable[[], PptSkillMount] | None = None,
) -> SkillResult:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.edit import build_edit_instruction, create_ppt_edit_agent

    if model is None:
        return _failed_result(f"flow-modify-{plan.plan_id}", "没有可执行的模型")
    pages = pptx.with_suffix("") / "pages"
    attempt = _attempt_directory(root)
    repaired = attempt / "repaired-pages"
    repaired.mkdir()
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair import (
        file_text,
        invoke_until_valid,
        require_html_pages,
        require_repair_status,
    )

    status_path = attempt / "repair_status.json"
    rubric_path = review_dir / "edit_rubrics.json"
    issue_ids = set(plan.source_issue_ids)
    for edit in plan.edits:
        issue_ids.update(edit.source_issue_ids)
    agent = create_ppt_edit_agent(
        workspace=attempt / "edit-agent", model=model, skill_mount=skill_mount() if skill_mount else None,
    )

    def _check(_result: Any) -> None:
        errors: list[str] = []
        try:
            require_html_pages(repaired)
        except ValueError as exc:
            errors.append(str(exc))
        try:
            require_repair_status(status_path, issue_ids)
        except ValueError as exc:
            errors.append(str(exc))
        if errors:
            raise ValueError("；".join(errors))

    def _preview(_result: Any) -> str:
        names = sorted(path.name for path in repaired.glob("page-*.pptx.html"))
        return "\n".join([*names, file_text(status_path)])

    await _invoke_edit_until_valid(
        invoke_until_valid,
        agent=agent,
        query=build_edit_instruction(
            plan_path=review_dir / "edit_plan.json",
            artifact_path=pages if pages.is_dir() else pptx,
            output_dir=repaired,
            status_path=status_path,
            rubric_path=rubric_path if rubric_path.is_file() else None,
            follow_existing_plan=True,
        ),
        workspace=root,
        conversation_id="ppt-edit",
        validate=_check,
        format_hint=_HTML_FORMAT + _STATUS_FORMAT,
        preview=_preview,
    )
    write_json(review_dir / "repair_status.json", load_json(attempt, "repair_status.json"))
    return await _publish_pages(root, repaired, f"flow-modify-{plan.plan_id}", "modify", "修复稿已导出", plan.plan_id)


async def _publish_pages(
    root: Path,
    pages: Path,
    request_id: str,
    operation: str,
    summary: str,
    plan_id: str = "",
    *,
    retry_render_error: bool = False,
) -> SkillResult:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import SlideRenderError, export_deck
    from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import assign_artifact, commit_run

    started = time.monotonic()
    assigned = assign_artifact(root, operation=operation, plan_id=plan_id)
    attempt = _attempt_directory(root)
    try:
        count = await export_deck(pages, attempt / "deck.pptx")
        shutil.copytree(pages, attempt / "source" / "pages")
    except Exception as exc:
        if retry_render_error and isinstance(exc, SlideRenderError):
            raise
        commit_run(root, request_id=request_id, operation=operation, status="failed", plan_id=plan_id)
        reason = str(exc).strip() or type(exc).__name__
        return _failed_result(request_id, f"HTML 生成或转换失败：{reason}", int(time.monotonic() - started))
    write_json(root / "pending_publication.json", {
        "attempt": attempt.name,
        "request_id": request_id, "operation": operation, "plan_id": plan_id,
        "artifact_id": assigned.artifact_id, "version": assigned.version, "file_uri": assigned.file_uri,
    })
    _finish_publication(root)
    return SkillResult(
        request_id=request_id,
        status="success",
        artifact=ArtifactRecord(
            artifact_id=assigned.artifact_id,
            version=assigned.version,
            file_uri=assigned.file_uri,
        ),
        execution=ExecutionReport(summary=summary, modified_slides=list(range(1, count + 1))),
        usage=UsageReport(runtime_seconds=int(time.monotonic() - started)),
    )


def _finish_publication(root: Path) -> None:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import commit_run

    marker = root / "pending_publication.json"
    if not marker.is_file():
        return
    try:
        record = load_json(root, marker.name)
        attempt_id = record.pop("attempt", "")
        index = root / "artifact_index.json"
        runs = load_json(root, index.name).get("runs", []) if index.is_file() else []
        published = any(
            run["artifact_id"] == record["artifact_id"] and run["status"] == "success" for run in runs
        )
        if not published:
            if not re.fullmatch(r"[0-9a-f]{32}", attempt_id):
                raise ValueError("Invalid PPT publication attempt")
            output = resolve_artifact(root, record["file_uri"])
            output.parent.mkdir(parents=True, exist_ok=True)
            attempt = root / "attempts" / attempt_id
            for source, target in ((attempt / "source", output.with_suffix("")), (attempt / "deck.pptx", output)):
                if source.exists() and not target.exists():
                    source.rename(target)
                elif source.exists() or not target.exists():
                    raise ValueError(f"Cannot reconcile PPT publication: {target.name}")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        # The attempt files are gone or the marker is unusable, so this publication can
        # never be reconciled. Clear it, or every later resume fails on the same record.
        marker.unlink(missing_ok=True)
        log_event("publication.abandoned", "挂起的发布无法对账，已清除标记", level="ERROR", error=str(error))
        raise
    if not published:
        commit_run(root, status="success", **record)
    marker.unlink()


def _failed_result(request_id: str, summary: str, runtime: int = 0) -> SkillResult:
    return SkillResult(
        request_id=request_id,
        status="failed",
        execution=ExecutionReport(summary=summary),
        usage=UsageReport(runtime_seconds=runtime),
    )


async def _evaluation_call(function, *args, **kwargs):
    """Keep the workspace locked until a non-cancellable evaluation worker exits."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stop_event = current_stop_event()
        if stop_event is not None:
            stop_event.set()
        budget = current_budget()
        if budget is not None:
            budget.pause()
        await asyncio.gather(worker, return_exceptions=True)
        raise


async def _evaluate(
    pptx: Path,
    brief: PptTaskSpec,
    requirement: str,
    review_dir: Path,
    artifact_id: str,
    evaluation_id: str,
    model_name: str,
    model: Any = None,
    *,
    baseline: EvaluationReport | None = None,
    cache: EvaluationReport | None = None,
    workspace: Path | None = None,
    brief_revision: int = 0,
    quality_target: float | None = None,
    approved_context: dict | None = None,
) -> EvaluationReport:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import review_run
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.artifact_visual import capture_artifact, review_artifact_visual
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import evaluation_endpoint

    with analysis_stage("evaluation_preparation"):
        run_path = prepare_review_input(pptx, brief, requirement, review_dir / "input", approved_context=approved_context)
    review_model = resolve_model_name(model, model_name)
    slide_texts = _slide_texts(pptx)
    cache = cache or baseline
    previous_issues = [issue for issue in baseline.issues if issue.source_probe != "instruction"] if baseline else []
    workspace = workspace or next(
        (parent.parent for parent in review_dir.parents if parent.name == "rounds"), review_dir.parent
    )
    with evaluation_endpoint(model) as endpoint:
        endpoint_hash = digest(endpoint)
        cached_content = _native_report(workspace, cache, "content")
        cached_visual = _native_report(workspace, cache, "visual")
        if cached_content.get("model") != review_model or cached_content.get("endpoint_hash") != endpoint_hash:
            cached_content = {}
        prior_blueprint = _native_report(workspace, baseline, "blueprint")
        fresh_blueprint = json.loads((run_path / "blueprint.json").read_text(encoding="utf-8"))
        if prior_blueprint and [s["slide_id"] for s in prior_blueprint["slides"]] == [
            s["slide_id"] for s in fresh_blueprint["slides"]
        ]:
            write_json(run_path / "blueprint.json", prior_blueprint)
        with analysis_stage("evaluation_preparation"):
            captured = await _evaluation_call(capture_artifact, pptx, review_dir / "visual", len(slide_texts))
        artifact_snapshots = captured[0] if page_files(pages_directory(pptx)) else None
        kwargs = {"baseline": cached_content} if cached_content else {}
        open_issues = [
            issue.model_dump(mode="json")
            for issue in previous_issues
            if issue.status in {"open", "planned", "regressed"}
        ]
        review_options = {
            "model": review_model, "cache_enabled": True,
            "turn_index": 1 if open_issues else 0, "open_issues": open_issues,
        }
        if artifact_snapshots is None:
            # Text-reconstructed pages cannot supply rendered layout evidence.
            review_options["probes"] = [
                probe for probe in grade.DEFAULT_PROBES if probe not in {"B01", "B07", "B09", "B10"}
            ]
        raw = await _evaluation_call(
            review_run, run_path, review_dir / "review", review_options,
            artifact_snapshots=artifact_snapshots, **kwargs,
        )
        visual = await _evaluation_call(
            review_artifact_visual, pptx, review_dir / "visual", len(slide_texts),
            captured=captured, baseline=cached_visual,
        )
        report = report_from_review(raw, artifact_id, evaluation_id)
        _add_verification_context(report.issues, raw.get("probes", []))
        visual_issues = [_quality_issue(item, index) for index, item in enumerate(visual["issues"], start=1)]
        grading = await _evaluation_call(
            grade.grade_deck,
            workspace,
            brief_revision,
            {"requirement": requirement, "brief": brief.model_dump(mode="json")},
            slide_texts,
            captured,
            review_model,
            fixed_records=raw.get("probes", []),
            previous_issues=previous_issues,
            coverage_reference_sha256=digest(_review_reference(requirement, brief, approved_context)),
            review_request=review_dir / "review" / "request.json",
        )
        findings, dedup_status, dedup_error = await _evaluation_call(
            deduplicate_probe_issues, [*report.issues, *visual_issues], grading.issues, previous_issues, review_model,
        )
        grading.report.deduplication_status = dedup_status
        grading.report.deduplication_error = dedup_error
        audit = []
        checks = await _evaluation_call(
            verify_open, previous_issues, slide_texts, captured[0], "", review_model,
            content_report=raw, grading=grading,
            audit=audit,
        )
        report.issues = merge_issues(previous_issues, findings, checks, evaluation_id)
        merged = {issue.issue_id: issue for issue in report.issues}
        for row in audit:
            issue = merged.get(row["issue_id"])
            if issue is None:
                row.update(verdict="open", evidence="已并入本轮检出问题")
            elif issue.verification != row["evidence"]:
                verdict = "open" if issue.verification == "本轮检查仍检出该问题" else "uncertain"
                row.update(verdict=verdict, evidence=issue.verification)
    visual_path = review_dir / "visual_report.json"
    content_path = review_dir / "content_cache.json"
    write_json(
        visual_path, {**visual, "report_path": str(visual_path)}
    )
    write_json(content_path, {**raw, "model": review_model, "endpoint_hash": endpoint_hash})
    ready = report.delivery_ready
    report.overall = grading.scores
    report.total_score = grading.total_score
    report.ppt_bench = grading.report
    report.score_is_measured = grading.total_score is not None
    report.visual_coverage_complete = visual["coverage_complete"]
    report.coverage_complete = (
        report.coverage_complete and report.visual_coverage_complete and grading.report.status == "complete"
    )
    verification_path = review_dir / "issue_verification.json"
    write_json(verification_path, {"evaluation_id": evaluation_id, "issues": audit})
    report.tracking_version = TRACKING_VERSION
    report.native_reports = {
        "verification": str(verification_path.resolve()),
        "visual": str(visual_path.resolve()), "content": str(content_path.resolve()),
        "blueprint": str((run_path / "blueprint.json").resolve()),
    }
    if baseline and baseline.coverage_complete and report.coverage_complete:
        report.regression_check, report.regression_slides = compare_regressions(
            baseline, report, _native_report(workspace, baseline, "visual"), visual,
        )
    unresolved = [issue for issue in report.issues if issue.status == "open"]
    report.ready_for_delivery = bool(
        ready and report.coverage_complete and report.regression_check.passed and not unresolved
        and all(item.status == "pass" for item in report.hard_constraints)
        and (quality_target is None or grading.total_score is not None and grading.total_score >= quality_target)
    )
    if not report.ready_for_delivery:
        report.recommended_next_action = "failed" if report.coverage_complete else "incomplete"
    return report


def _fresh_dir(path: Path) -> Path:
    """Replace a directory so a second run in the same workspace can write it."""
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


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


def _fallback_page(number: int, text: str) -> str:
    body = html.escape(text.strip() or "（本页没有可提取的文字）")
    paragraphs = "".join(f"<p>{line}</p>" for line in body.splitlines() if line.strip())
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>slide {number}</title></head><body><main><h1>第 {number} 页</h1>{paragraphs}</main></body></html>"
    )


def _source(brief: PptTaskSpec, requirement: str) -> str:
    return _spec_source(brief, requirement)


def _spec_source(brief: PptTaskSpec, requirement: str) -> str:
    lines = [f"# {brief.topic or '演示文稿'}", "", requirement.strip(), ""]
    labeled = [
        ("目的", brief.presentation_goal),
        ("场景", brief.usage_scenario),
        ("受众", brief.audience),
        ("核心信息", brief.key_message),
        ("叙事", brief.narrative_structure),
        ("表达", brief.presentation_style),
        ("视觉", brief.visual_style),
    ]
    for label, value in labeled:
        if value.strip():
            lines.append(f"- {label}：{value}")
    if brief.content_scope.cover:
        lines.append("覆盖：" + "；".join(brief.content_scope.cover))
    if brief.content_scope.emphasis:
        lines.append("重点：" + "；".join(brief.content_scope.emphasis))
    if brief.content_scope.exclude:
        lines.append("排除：" + "；".join(brief.content_scope.exclude))
    if brief.outline_requirements:
        lines.extend(f"- {item}" for item in brief.outline_requirements)
    if brief.reference_materials:
        lines.append("资料：" + "；".join(brief.reference_materials))
    if brief.templates:
        lines.append("模板：" + "；".join(brief.templates))
    if brief.other_notes.strip():
        lines.append("其他注意事项：" + brief.other_notes.strip())
    return "\n".join(lines).strip() + "\n"


def _status_score(status: str) -> float:
    if status == "passed":
        return 100.0
    if status == "failed":
        return 60.0
    return 0.0



def _add_verification_context(issues: list[Issue], probes: list[dict]) -> None:
    by_probe = {probe.get("probe_id"): probe.get("parts", [probe]) for probe in probes or []}
    for issue in issues:
        target = set(issue.affected_slides)
        scopes = [part for part in by_probe.get(issue.source_probe, [])
                  if target <= set(part.get("scope_slide_ids", []))]
        if len(scopes) == 1:
            issue.verification_target.update(
                scope_slide_ids=scopes[0].get("scope_slide_ids", []),
                requires_vision=scopes[0].get("requires_vision", False),
            )


def _native_report(root: Path, report: EvaluationReport | None, name: str) -> dict:
    if report is None or not report.native_reports.get(name):
        return {}
    path = Path(report.native_reports[name]).resolve()
    if not path.is_relative_to(root.resolve()):
        return {}
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            return {}
        if name == "visual" and (not isinstance(result.get("pages"), dict) or any(
            not isinstance(page, dict) or not {"probes", "validity"} <= page.keys()
            or not isinstance(page["probes"], list) or not isinstance(page["validity"], dict)
            or not page["probes"]
            or any(not isinstance(probe, dict) or not isinstance(probe.get("issues"), list)
                   or "status" not in probe for probe in page["probes"])
            for page in result["pages"].values()
        )):
            return {}
        if name == "content" and (not isinstance(result.get("probes"), list) or any(
            not isinstance(probe, dict) or "probe_id" not in probe
            or not isinstance(probe.get("parts", [probe]), list)
            or any(not isinstance(part, dict) or not isinstance(part.get("issues"), list)
                   for part in probe.get("parts", [probe]))
            for probe in result["probes"]
        )):
            return {}
        if name == "blueprint" and (not isinstance(result.get("slides"), list) or any(
            not isinstance(slide, dict) or "slide_id" not in slide for slide in result["slides"]
        )):
            return {}
        return result
    except (ValueError, OSError):
        return {}


def _quality_issue(item: dict[str, Any], index: int) -> Issue:
    probe = str(item.get("probe_id") or item.get("rubric_id") or "quality")
    evidence = item.get("evidence")
    description = str(item.get("description") or _evidence_text(evidence) or probe)
    suggestion = str(item.get("suggestion") or "")
    needs_spatial_suggestion = not suggestion and probe.startswith("spatial.")
    if needs_spatial_suggestion and isinstance(evidence, dict) and evidence.get("details"):
        details = json.dumps(evidence["details"], ensure_ascii=False)[:1200]
        suggestion = f"修复本页的 {probe.removeprefix('spatial.')} 问题。定位信息：{details}"
    return Issue(
        issue_id=str(item.get("issue_id") or f"{probe}-{index}"),
        category=probe,
        tracking_key=finding_key(item, probe, _slides(item)),
        source_probe=probe,
        confirmed=item.get("observation_status") != "unconfirmed",
        verification_target={key: item[key] for key in ("selector", "kind", "fix_detail", "sub_type") if key in item}
        | ({key: evidence[key] for key in ("object_refs", "source_refs", "observed_text") if key in evidence}
           if isinstance(evidence, dict) else {}),
        severity=_SEVERITY.get(str(item.get("severity") or ""), "medium"),
        affected_slides=_slides(item),
        description=description,
        evidence=_evidence_text(evidence),
        suggestion=suggestion,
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


__all__ = [
    "BriefTurn",
    "FlowResult",
    "prepare_review_input",
    "report_from_review",
    "run_rounds",
]
