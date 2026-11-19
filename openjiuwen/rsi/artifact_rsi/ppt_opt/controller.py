"""Brief interaction and resumable automatic presentation optimization."""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

from filelock import FileLock

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import Budget, BudgetExceeded, budget_scope
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import bind_context, log_event, log_issues, task_entry
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer import decide
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer.schema import DecisionPolicy, EvaluationReport
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter import SkillResult, resolve_artifact
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import ArtifactRecord, ExecutionReport
from openjiuwen.rsi.artifact_rsi.ppt_opt.state import TERMINAL, FlowConfig, load_task, transition, write_json


def _lock(root):
    root.mkdir(parents=True, exist_ok=True)
    return FileLock(str(root / ".task.lock"), timeout=0)


@task_entry
def confirm_brief(workspace: str | Path, revision: int) -> dict:
    """Confirm exactly the displayed revision; call run_rounds to continue."""
    root = Path(workspace)
    with _lock(root):
        task = load_task(root)
        _waiting(task, revision)
        task["brief_confirmation"] = {"revision": revision, "source": "user", "at": time.time()}
        write_json(root / "task.json", task)
        log_event("brief.confirmed", "用户已确认 Brief", revision=revision, source="user")
        return task


@task_entry
def revise_brief(workspace: str | Path, revision: int, feedback: str) -> dict:
    """Queue a revision request (or answer a clarification) for the next run."""
    if not feedback.strip():
        raise ValueError("feedback is required")
    root = Path(workspace)
    with _lock(root):
        task = load_task(root)
        _waiting(task, revision, clarification=True)
        task["brief_feedback"] = feedback.strip()
        task.setdefault("brief_feedback_history", []).append(feedback.strip())
        task["brief_confirmation"] = None
        task["brief_deadline"] = None
        transition(root, task, "BRIEF_ALIGN", "用户修订 Brief")
        log_event("brief.revision_requested", "已接收 Brief 修订请求", revision=revision)
        return task


@task_entry
def cancel_task(workspace: str | Path) -> None:
    """Request cancellation, including while a task is running."""
    root = Path(workspace)
    load_task(root)
    write_json(root / "cancel.json", {"at": time.time()})
    log_event("task.cancel_requested", "已请求终止任务")


def _waiting(task, revision, clarification=False):
    if task["status"] != "WAIT_USER" or task.get("brief_confirmation"):
        raise ValueError("Brief 已确认或任务不在等待阶段，不支持后续内容反馈")
    if revision != task.get("brief_revision", 0):
        raise ValueError("Brief revision 已过期")
    if not clarification and task.get("wait_reason") != "brief_confirmation":
        raise ValueError("关键输入尚未补齐")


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
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import FlowResult

    selected = task.get("best_artifact") or task.get("current_artifact")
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


@task_entry
async def run_task(
    requirement,
    *,
    workspace,
    rounds,
    model,
    model_name,
    align_brief,
    generate_deck,
    evaluate_deck,
    modify_deck,
    config=None,
):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import _align_brief, _evaluate, _generate, _modify

    if rounds < 1 or not requirement.strip():
        raise ValueError("requirement and positive rounds are required")
    root = Path(workspace).resolve()
    with _lock(root):
        settings = config or FlowConfig()
        task = load_task(root) if (root / "task.json").exists() else _new(requirement.strip(), rounds, settings)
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
                brief = PptBrief.model_validate_json((root / "brief.json").read_text(encoding="utf-8"))
                _candidate(root, task, brief, settings)
        settings = FlowConfig.model_validate(task["config"]).model_copy(update={"max_tokens": None})
        task["config"] = settings.model_dump()
        write_json(root / "task.json", task)
        brief = (
            PptBrief.model_validate_json((root / "brief.json").read_text(encoding="utf-8"))
            if (root / "brief.json").exists()
            else None
        )
        if task["status"] in TERMINAL:
            return _result(task, brief)
        budget = Budget(root / "budget")
        budget.initialize(None, settings.max_runtime_seconds)
        budget.recover()
        budget.start()
        with budget_scope(budget.directory):
            try:
                budget.check()
                if task["status"] == "INIT":
                    transition(root, task, "BRIEF_ALIGN")
                if task["status"] == "BRIEF_ALIGN":
                    log_event("brief.align.start", "开始整理 Brief")
                    context = task["requirement"]
                    if task.get("brief_feedback"):
                        context += "\n当前候选 Brief：" + (brief.model_dump_json() if brief else "无")
                        context += "\n用户补充/修改：" + "\n".join(
                            task.get("brief_feedback_history", [task["brief_feedback"]])
                        )
                    turn = await (align_brief or _align_brief)(context, root, model)
                    if turn.brief is None:
                        task.update(wait_reason="clarification", question=turn.question, brief_deadline=None)
                        transition(root, task, "WAIT_USER", "需要关键输入")
                        log_event("brief.clarification_required", "Brief 缺少关键输入，等待用户补充")
                        return _result(task, brief)
                    brief = turn.brief
                    if brief.input_kind in {"material", "template"} and (
                        not brief.material_paths
                        or any(not Path(path).is_absolute() for path in brief.material_paths)
                        or (brief.input_kind == "template" and not brief.template_branch)
                    ):
                        task.update(
                            wait_reason="clarification",
                            question="需要有效的素材/模板绝对路径及模板路由",
                            brief_deadline=None,
                        )
                        transition(root, task, "WAIT_USER", "需要关键输入")
                        log_event("brief.clarification_required", "素材路径或模板路由缺失，等待用户补充")
                        return _result(task, brief)
                    _candidate(root, task, brief, settings)
                    return _result(task, brief)
                if task["status"] == "WAIT_USER":
                    if task.get("wait_reason") != "brief_confirmation":
                        return _result(task, brief)
                    if not task.get("brief_confirmation"):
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
                    if brief.input_kind == "edit":
                        transition(root, task, "STOPPED", "编辑不走这轮生成")
                        return _result(task, brief)
                    task.update(wait_reason=None, question="")
                    transition(root, task, "RENDER" if task.get("current_artifact") else "GENERATE")
                return await _optimize(
                    root,
                    task,
                    brief,
                    settings,
                    budget,
                    model,
                    model_name,
                    generate_deck or _generate,
                    evaluate_deck or _evaluate,
                    modify_deck or _modify,
                )
            except BudgetExceeded as exc:
                log_event("task.budget_stop", "任务预算或终止条件触发", level="WARNING", reason=str(exc))
                transition(root, task, "STOPPED", str(exc))
                return _result(task, brief)
            except Exception as exc:
                log_event("task.error", "任务执行失败", level="ERROR", error=exc)
                if task["status"] not in TERMINAL:
                    transition(root, task, "STOPPED", f"执行失败：{type(exc).__name__}: {exc}")
                return _result(task, brief)
            finally:
                budget.pause()
                task["budget"] = budget.snapshot()
                write_json(root / "task.json", task)
                log_event("budget.summary", "任务消耗统计已保存", **task["budget"])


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


async def _call(root, task, settings, budget, stage, key, function, *args):
    """Retry only explicitly transient failures, with durable attempt limits."""
    while True:
        budget.check()
        bind_context(stage=stage)
        started = time.monotonic()
        log_event(stage.lower() + ".start", "阶段执行开始", attempt=task["retries"].get(key, 0) + 1)
        try:
            remaining = budget.snapshot()["max_runtime_seconds"] - budget.snapshot()["used_runtime_seconds"]
            result = await asyncio.wait_for(function(*args), timeout=max(0.001, remaining))
            artifact = getattr(result, "artifact", None)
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
        except (TimeoutError, ConnectionError, OSError) as exc:
            log_event(
                stage.lower() + ".error",
                "阶段执行异常",
                level="ERROR",
                error=exc,
                elapsed_seconds=time.monotonic() - started,
            )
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


async def _optimize(root, task, brief, settings, budget, model, model_name, generate, evaluate, modify):
    # Successful outputs are committed before advancing. An interrupted side effect
    # is never reissued without a committed result.
    if task.get("inflight"):
        index_path = root / "artifact_index.json"
        index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
        request_id = (
            "flow-generate" if task["inflight"] == "generate" else f"flow-modify-{task['current_iteration'] + 1}"
        )
        committed = [
            item
            for item in index.get("runs", [])
            if item.get("request_id") == request_id and item.get("status") == "success"
        ]
        if not committed or not resolve_artifact(root, committed[-1]["file_uri"]).is_file():
            transition(root, task, "STOPPED", "上次调用结果不明，保留产物，请核验后创建恢复任务")
            return _result(task, brief)
        item = committed[-1]
        log_event("artifact.recovered", "复用已成功提交的产物", artifact_id=item["artifact_id"])
        if task["inflight"] == "modify":
            task["current_iteration"] += 1
        task.update(
            current_artifact={key: item[key] for key in ("artifact_id", "version", "file_uri")},
            inflight=None,
            pending_edit_plan_id=None,
            wait_reason=None,
            question="",
        )
        transition(root, task, "RECOVERY", "找到已提交产物")
        transition(root, task, "RENDER")
    if task["status"] == "GENERATE":
        task["inflight"] = "generate"
        write_json(root / "task.json", task)
        draft = await _call(root, task, settings, budget, "GENERATE", "generate", generate, brief, root, model)
        if draft.status != "success" or draft.artifact is None:
            transition(root, task, "STOPPED", f"初稿生成失败：{draft.execution.summary}")
            return _result(task, brief)
        task.update(current_artifact=draft.artifact.model_dump(), inflight=None)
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
        if report_path.exists():
            report = EvaluationReport.model_validate_json(report_path.read_text(encoding="utf-8"))
            log_event("evaluation.reused", "复用已保存的评估报告", report_path=str(report_path))
            if report.artifact_id != artifact_id:
                raise ValueError("评估报告与当前版本不匹配")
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
            ready_for_delivery=report.overall.ready_for_delivery,
        )
        log_issues(report.model_dump(), report_path=report_path)
        _record_review(task, record, report, settings)
        write_json(root / "task.json", task)
        if (root / "cancel.json").exists():
            raise BudgetExceeded("用户终止")
        if _passed(report, settings):
            transition(root, task, "COMPLETED", "达到质量目标")
            return _result(task, brief)
        budget.check()
        if iteration >= task["max_iterations"]:
            transition(root, task, "STOPPED", "达到最大优化轮次")
            return _result(task, brief)
        if task["low_gain_rounds"] >= settings.convergence_rounds:
            transition(root, task, "CONVERGED", "连续优化收益不足")
            return _result(task, brief)
        transition(root, task, "PLAN")
        plan = decide(report, DecisionPolicy(quality_target=settings.quality_target))
        log_event(
            "plan.created",
            "已生成修改计划",
            plan_id=plan.plan_id,
            edit_count=len(plan.edits),
            target_slides=[edit.target.slide for edit in plan.edits],
            plan_path=str(review_dir / "edit_plan.json") if plan.edits else None,
        )
        if not plan.edits:
            transition(root, task, "STOPPED", "未达标且没有可执行的修改")
            return _result(task, brief)
        write_json(review_dir / "edit_plan.json", plan.model_dump())
        task["pending_edit_plan_id"] = plan.plan_id
        transition(root, task, "EXECUTE")
        task["inflight"] = "modify"
        write_json(root / "task.json", task)
        revised = await _call(
            root,
            task,
            settings,
            budget,
            "EXECUTE",
            f"modify-{iteration}",
            modify,
            plan.to_adapter_plan(),
            pptx,
            root,
            f"flow-modify-{iteration + 1}",
            model,
        )
        if revised.status != "success" or revised.artifact is None:
            transition(root, task, "STOPPED", f"修改失败：{revised.execution.summary}")
            return _result(task, brief)
        task.update(
            current_iteration=iteration + 1,
            current_artifact=revised.artifact.model_dump(),
            pending_edit_plan_id=None,
            inflight=None,
        )
        transition(root, task, "RENDER")


def _passed(report, settings):
    return (
        report.coverage_complete
        and report.overall.ready_for_delivery
        and report.regression_check.passed
        and all(item.status == "pass" for item in report.hard_constraints)
        and not any(
            item.status in {"open", "regressed"} and item.severity in {"critical", "high"} for item in report.issues
        )
        and report.overall.total_score >= settings.quality_target
    )


def _record_review(task, record, report, settings):
    if report.artifact_id in task["versions"]:
        return
    issues = sorted(
        {
            json.dumps([item.category, sorted(item.affected_slides), item.description], ensure_ascii=False)
            for item in report.issues
            if item.status in {"open", "regressed"}
        }
    )
    hard = [item.requirement_id for item in report.hard_constraints if item.status != "pass"]
    signature = sorted(issues + [f"hard:{item}" for item in hard])
    entry = dict(
        artifact=record,
        evaluation_id=report.evaluation_id,
        score=report.overall.total_score,
        score_is_measured=report.score_is_measured,
        signature=signature,
        coverage_complete=report.coverage_complete,
        qualified=_passed(report, settings),
        rank=[
            int(report.coverage_complete),
            int(not hard and report.regression_check.passed),
            int(_passed(report, settings)),
            report.overall.total_score if report.score_is_measured else -len(signature),
            -len(signature),
        ],
    )
    previous = task.get("last_review")
    if previous and report.coverage_complete and previous["coverage_complete"]:
        gain = (
            entry["score"] - previous["score"] >= settings.minimum_improvement
            if report.score_is_measured and previous["score_is_measured"]
            else set(signature) < set(previous["signature"])
        )
        task["low_gain_rounds"] = 0 if gain else task["low_gain_rounds"] + 1
    task["last_review"] = entry
    task["versions"][report.artifact_id] = entry
    best = task.get("best_artifact_id")
    if report.coverage_complete and (best is None or entry["rank"] > task["versions"][best]["rank"]):
        task.update(best_artifact_id=report.artifact_id, best_artifact=record)
        log_event(
            "artifact.best_updated",
            "最佳版本已更新",
            previous_artifact_id=best,
            artifact_id=report.artifact_id,
            qualified=entry["qualified"],
        )
