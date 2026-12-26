# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Iterative benchmark optimization for one standalone Expert Harness."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from openjiuwen.harness.resources import load_plugin_package
from openjiuwen.rsi.events import EventStatus, NodeStageEvent, OnEvent, emit
from openjiuwen.rsi.harness_rsi.config import AutoCoordinatingHarnessConfig
from openjiuwen.rsi.harness_rsi.config.config import (
    HARNESS_PROVIDER_BACKEND,
    SINGLE_HARNESS_BACKEND,
    EvaluatorConfig,
    evaluator_protocol_config,
)
from openjiuwen.rsi.harness_rsi.data_loader import DataLoader, load_json_cases
from openjiuwen.rsi.harness_rsi.evaluation_result_analyzer import (
    EvaluationResultAnalyzer,
)
from openjiuwen.rsi.harness_rsi.evaluator import TeamEvaluator
from openjiuwen.rsi.harness_rsi.evaluator.baseline_context import BaselineJudgeContext
from openjiuwen.rsi.harness_rsi.evaluator.optimization_signals import (
    evaluation_optimization_signals,
)
from openjiuwen.rsi.harness_rsi.evaluator.requirement_results import (
    ATOMIC_CHECK_GROUP,
    FAIL_TO_PASS_GROUP,
    PASS_TO_PASS_GROUP,
    evaluation_requirement_results,
)
from openjiuwen.rsi.harness_rsi.evaluator.trajectory_usage import (
    collect_jsonl_pre_edit_successful_usage,
    collect_jsonl_successful_usage,
    collect_pre_edit_successful_usage,
    collect_successful_skill_names,
    collect_successful_tool_names,
)
from openjiuwen.rsi.harness_rsi.improver_evolution.policy import (
    default_improver_policy,
    load_improver_policy,
)
from openjiuwen.rsi.harness_rsi.member_optimizer import MemberOptimizer
from openjiuwen.rsi.harness_rsi.member_optimizer.hypothesis import (
    compile_optimization_hypotheses,
    load_optimization_hypotheses,
)
from openjiuwen.rsi.harness_rsi.member_optimizer.loader import AnalysisUnavailableError, load_analysis_ref
from openjiuwen.rsi.harness_rsi.member_optimizer.path_layout import (
    MemberOptimizerPathLayout,
)
from openjiuwen.rsi.harness_rsi.member_optimizer.plugin_manifest import (
    prepare_plugin_registries,
    synchronize_plugin_manifest,
)
from openjiuwen.rsi.harness_rsi.schema import (
    DatasetArtifact,
    EvaluationResultAnalysisInvocation,
)
from openjiuwen.rsi.harness_rsi.single_harness.behavior_check import check_candidate_behavior, feedback_route
from openjiuwen.rsi.harness_rsi.single_harness.runtime_evidence import inconclusive_capability_cases
from openjiuwen.rsi.harness_rsi.single_harness.events_translate import (
    active_epoch_node_event,
    analysis_stage_payload,
    case_stage_payload,
    epoch_node_event,
    generate_stage_payload,
    progress_event,
    root_node_event,
    source_reuse_stage_payload,
)
from openjiuwen.rsi.harness_rsi.single_harness.source_evidence import (
    evaluation_context,
    matching_cases,
    materialize_source,
    stamp_evaluation,
)
from openjiuwen.rsi.usage import ModelUsageObserver, bind_model_usage, model_usage_stage, set_usage_node

_ALLOWED_ACTION_GROUPS = ["prompt", "skill", "tool", "rail", "config"]
_ALLOWED_PROMPT_SURFACES = ["prompt_section"]
# A third-party harness provider receives only rendered prompt sections.
_ACTION_GROUPS_BY_BACKEND = {
    SINGLE_HARNESS_BACKEND: _ALLOWED_ACTION_GROUPS,
    HARNESS_PROVIDER_BACKEND: ["prompt"],
}


def _raise_if_cancelled() -> None:
    """Cooperatively abort a running orchestrator when its task is cancelled."""
    task = asyncio.current_task()
    if task is not None and task.cancelling() > 0:
        raise asyncio.CancelledError()


@dataclass(frozen=True, slots=True)
class IterativeSingleHarnessRequest:
    """Inputs for a resumable epoch/batch optimization run."""

    dataset_files: list[str]
    harness_refs_path: str
    output_dir: str
    dataset_id: str = "single_harness_benchmark"
    resume: bool = False
    baseline_eval_ref_path: str = ""
    auto_full_baseline: bool = False
    task_id: str = ""
    max_iteration: int | None = None

    def __post_init__(self) -> None:
        """One public iteration is one complete epoch, not an agent step."""
        if self.max_iteration is None:
            return
        if isinstance(self.max_iteration, bool) or not isinstance(self.max_iteration, int):
            raise ValueError("max_iteration must be an integer greater than or equal to 1")
        if self.max_iteration < 1:
            raise ValueError("max_iteration must be an integer greater than or equal to 1")


@dataclass(frozen=True, slots=True)
class IterativeSingleHarnessResult:
    """Final artifacts from an iterative single-harness run."""

    state_path: str
    report_path: str
    current_harness_refs_path: str
    best_harness_refs_path: str
    published_harness_refs_path: str
    best_score: float | None


def _llm_judge_protocol(evaluator: EvaluatorConfig) -> dict[str, Any]:
    method = evaluator.evaluation_method.strip().lower().replace("-", "_")
    if method != "llm_as_judge":
        return {}
    from openjiuwen.rsi.harness_rsi.evaluator.judger.judge_evidence import judge_protocol_identity

    try:
        protocol = judge_protocol_identity(evaluator.score_mode, evaluator.judge_baseline_comparison)
    except TypeError:
        protocol = judge_protocol_identity()
    if evaluator.score_mode == "binary":
        contract = "threshold_binary_v1"
    else:
        contract = "continuous"
    return {"llm_judge_score_contract": contract, "judge_protocol": protocol}


class SingleHarnessIterativeOptimizationOrchestrator:
    """Run epochs, batches, candidate gates, and checkpoints for one harness.

    This is a single-harness control plane. It never constructs or optimizes a
    Team Skill, never generates a dataset, and never invokes Team execution.
    The member optimizer is machine-restricted to member-local Skill, Prompt
    Section, Tool, and Rail surfaces even when the caller omits those
    restrictions from YAML. Identity, soul, subagent, and Team Skill surfaces
    stay closed. With the ``harness_provider`` backend the cases are answered
    by a third-party provider, which only receives rendered prompt sections,
    so the optimizer is restricted to the Prompt Section surface.
    """

    def __init__(
        self,
        config: AutoCoordinatingHarnessConfig,
        *,
        evaluator: Any | None = None,
        analyzer: Any | None = None,
        member_optimizer: Any | None = None,
        data_loader: Any | None = None,
    ) -> None:
        action_groups = _ACTION_GROUPS_BY_BACKEND.get(config.evaluator.backend)
        if action_groups is None:
            raise ValueError(
                "SingleHarnessIterativeOptimizationOrchestrator requires config.evaluator.backend "
                "'single_harness' or 'harness_provider'"
            )
        if not config.scheduling.full_evaluation_enabled:
            raise ValueError("iterative single-harness optimization requires the epoch full checkpoint")
        config.scheduling.validate()
        if config.member_optimizer.sibling_candidate_count != 1 or config.member_optimizer.improver_policy_ref:
            raise ValueError("single-harness optimization requires one candidate and no improver evolution policy")
        restricted_member_config = replace(
            config.member_optimizer,
            action_group_configs=list(action_groups),
            allowed_action_groups=list(action_groups),
            allowed_prompt_surfaces=list(_ALLOWED_PROMPT_SURFACES),
            runtime_iteration_hard_limit=config.evaluator.solver_max_iterations_hard_limit,
            candidate_holdout_cases=0,
            max_roles_per_run=1,
            max_actions_per_plan=(
                config.member_optimizer.max_actions_per_plan if config.member_optimizer.max_actions_per_plan > 0 else 3
            ),
        )
        self.config = replace(
            config, member_optimizer=restricted_member_config,
            evaluator=(
                replace(config.evaluator, score_mode="continuous")
                if config.promotion.continuous
                else config.evaluator
            ),
        )
        self.evaluator = evaluator or TeamEvaluator(self.config.evaluator)
        self.analyzer = analyzer or EvaluationResultAnalyzer(self.config.evaluation_result_analyzer)
        self.member_optimizer = member_optimizer or MemberOptimizer(restricted_member_config)
        self.data_loader = data_loader or DataLoader(self.config.data_loader)
        policy_ref = restricted_member_config.improver_policy_ref.strip()
        self.improver_policy = (
            load_improver_policy(Path(policy_ref).expanduser().resolve()) if policy_ref else default_improver_policy()
        )
        self._explicit_improver_policy = bool(policy_ref)

    async def run(
        self,
        request: IterativeSingleHarnessRequest,
        *,
        on_event: OnEvent | None = None,
    ) -> IterativeSingleHarnessResult:
        async with ModelUsageObserver(on_event).observe() as observer:
            cancelled = False
            failed = False
            try:
                return await self._run(request, on_event=on_event)
            except asyncio.CancelledError:
                # The provider may cancel the evaluator's execution task
                # directly.  In that case the CancelledError reaches this
                # coroutine without incrementing this task's cancelling()
                # counter, but the whole RSI run is still terminated.
                cancelled = True
                raise
            except Exception:
                failed = True
                if observer.state is not None:
                    observer.state["status"] = "failed"
                raise
            finally:
                # A worker-initiated termination cancels the running
                # orchestrator coroutine.  Persist a durable ``terminated``
                # state so restarts/recovery do not resurrect this run.
                task = asyncio.current_task()
                cancelled = cancelled or (task is not None and task.cancelling() > 0)
                if cancelled and observer.state is not None:
                    observer.state["status"] = "terminated"
                # Include interrupted calls even when the controller aborts.
                # The call ledger is the reconciliation source after a crash.
                await observer.finish_pending()
                if observer.state is not None:
                    directory = Path(request.output_dir).expanduser().resolve()
                    _write_yaml_atomic(directory / "single_harness_state.yaml", observer.state)
                    report_path = directory / "single_harness_report.yaml"
                    if report_path.is_file():
                        report = _read_yaml(report_path)
                        report["usage"] = observer.state.get("usage")
                        report["model_calls_path"] = observer.state.get("model_calls_path", "")
                        report["status"] = observer.state.get("status", report.get("status"))
                        _write_yaml_atomic(report_path, report)
                if cancelled or failed:
                    try:
                        await emit(on_event, EventStatus(status="terminated" if cancelled else "failed"))
                    except Exception:  # noqa: BLE001 - delivery failure must not mask the original error
                        pass

    async def _run(
        self,
        request: IterativeSingleHarnessRequest,
        *,
        on_event: OnEvent | None = None,
    ) -> IterativeSingleHarnessResult:
        output_dir = Path(request.output_dir).expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        state_path = output_dir / "single_harness_state.yaml"
        report_path = output_dir / "single_harness_report.yaml"
        source_refs = str(Path(request.harness_refs_path).expanduser().resolve())
        _validate_single_harness_refs(source_refs)
        dataset = _dataset_artifact(request)
        dataset_dir = Path(dataset.dataset_dir)
        fingerprint = _request_fingerprint(
            request,
            source_refs,
            sibling_candidate_count=self.config.member_optimizer.sibling_candidate_count,
            improver_policy_digest=self.improver_policy.canonical_digest,
        )
        resuming_existing_state = bool(request.resume and state_path.is_file())
        state = _load_or_create_state(
            state_path=state_path,
            resume=request.resume,
            fingerprint=fingerprint,
            source_harness_refs_path=source_refs,
            dataset=dataset,
            allowed_action_groups=self.config.member_optimizer.allowed_action_groups,
        )
        policy = asdict(self.config.promotion)
        stored_policy = dict(state.get("promotion_policy", {"policy_version": "legacy_epoch_v1"}))
        if stored_policy.get("policy_version") == "legacy_epoch_v1":
            stored_policy.pop("confirmation_runs", None)
            stored_policy.setdefault("min_improvement", 0.05)
            stored_policy.setdefault("non_target_max_regression", 0.05)
        if request.resume and stored_policy != policy:
            if self.config.promotion.continuous or "promotion_policy" in state:
                raise ValueError("promotion policy changed; start a new task")
        state["promotion_policy"] = policy
        max_epochs = self.config.max_epochs if request.max_iteration is None else request.max_iteration
        stored_limit = state.get("max_iteration")
        if request.resume and stored_limit is not None:
            if request.max_iteration is not None and request.max_iteration != stored_limit:
                raise ValueError("resume max_iteration does not match the original run")
            max_epochs = int(stored_limit)
        state["max_iteration"] = max_epochs
        stored_task_id = str(state.get("task_id", "") or "")
        if request.resume and stored_task_id and request.task_id:
            if stored_task_id != request.task_id:
                raise ValueError("resume task_id does not match single-harness state")
        state["task_id"] = request.task_id or stored_task_id
        await bind_model_usage(state, output_dir)
        state["improver_policy"] = {
            "version_id": self.improver_policy.version_id,
            "policy_digest": self.improver_policy.canonical_digest,
            "policy_ref": self.config.member_optimizer.improver_policy_ref,
            "explicit": self._explicit_improver_policy,
        }
        all_cases = load_cases(dataset.dataset_files)
        protocol_signature = self._evaluation_context(all_cases, source_refs)["signature"]
        if request.resume and state.get("evaluation_protocol_signature", protocol_signature) != protocol_signature:
            raise ValueError("run evaluation configuration or initial Harness changed; start a new run")
        state["evaluation_protocol_signature"] = protocol_signature
        if request.resume and state.get("status") == "completed":
            _ensure_final_publication(state=state, output_dir=output_dir)
            _write_yaml_atomic(state_path, state)
            _write_yaml_atomic(report_path, _build_report(state, dataset))
            return _result_from_state(state, state_path, report_path)

        state["status"] = "running"
        total_iterations = max_epochs
        all_case_ids = {str(case.get("case_id", "") or "") for case in all_cases if str(case.get("case_id", "") or "")}
        baseline_before = str(state.get("baseline_eval_ref_path", "") or "")
        _initialize_frozen_baseline(
            state,
            baseline_eval_ref_path=request.baseline_eval_ref_path,
            source_harness_refs_path=source_refs,
            expected_case_ids=all_case_ids,
        )
        missing_baseline = not str(state.get("baseline_eval_ref_path", "") or "")
        needs_baseline = (request.auto_full_baseline or self.config.promotion.continuous) and missing_baseline
        if not resuming_existing_state or needs_baseline:
            _write_yaml_atomic(state_path, state)
            await emit(on_event, root_node_event(state))
            await emit(on_event, progress_event(state, total_iterations=total_iterations))
        if needs_baseline:
            set_usage_node("h0")
            baseline_eval_ref = await self._evaluate(
                cases=all_cases,
                harness_refs_path=source_refs,
                output_dir=output_dir / "evaluations" / "frozen_baseline",
                case_concurrency=self.config.scheduling.full_evaluation_concurrency,
                dataset=dataset,
                node_ref="h0",
                on_event=on_event,
            )
            _initialize_frozen_baseline(
                state,
                baseline_eval_ref_path=baseline_eval_ref,
                source_harness_refs_path=source_refs,
                expected_case_ids=all_case_ids,
            )
        _write_yaml_atomic(state_path, state)
        baseline_after = str(state.get("baseline_eval_ref_path", "") or "")
        if baseline_after and baseline_after != baseline_before:
            await emit(on_event, root_node_event(state))
            await emit(on_event, progress_event(state, total_iterations=total_iterations))
        if self.config.promotion.continuous:
            from openjiuwen.rsi.harness_rsi.single_harness.continuous import run_continuous

            return await run_continuous(
                self, request=request, state=state, dataset=dataset, all_cases=all_cases,
                output_dir=output_dir, max_epochs=max_epochs, on_event=on_event,
            )
        current_refs = str(state["best_harness_refs_path"])
        for epoch in range(1, max_epochs + 1):
            _raise_if_cancelled()
            existing_checkpoint = next(
                (item for item in state["epoch_checkpoints"] if int(item.get("epoch", 0) or 0) == epoch),
                None,
            )
            if request.resume and existing_checkpoint is not None:
                current_refs = str(state["best_harness_refs_path"])
                state["current_harness_refs_path"] = current_refs
                state["working_harness_refs_path"] = current_refs
                continue

            current_refs = str(state["best_harness_refs_path"])
            working_retained_case_ids = set(state.get("retained_case_ids", []))
            epoch_start_refs = current_refs
            epoch_start_score = _number(state.get("best_score"))
            epoch_start_retained_case_ids = set(working_retained_case_ids)
            prior_eval_refs = _prior_eval_refs_from_state(state)
            # Retention protects historical successes at promotion; it is not a
            # permanent exemption from analysis after a matching replay fails.
            source_selection_refs = current_refs
            source_passing_case_ids = self._source_passing_case_ids(all_cases, current_refs, prior_eval_refs)
            if all_case_ids <= source_passing_case_ids:
                break
            epoch_node_ref = f"epoch-{epoch:03d}"
            set_usage_node(epoch_node_ref)
            state["active_epoch"] = epoch
            state["active_epoch_before_harness_refs_path"] = epoch_start_refs
            _write_yaml_atomic(state_path, state)
            active_event = active_epoch_node_event(state)
            if active_event is not None:
                await emit(on_event, active_event)
            if callable(getattr(type(self.data_loader), "load_files", None)):
                planned_batches = list(self.data_loader.load_files(request.dataset_files, epoch=epoch))
            else:
                planned_batches = list(self.data_loader.load(str(dataset_dir), epoch=epoch))
            batches = _validate_and_filter_planned_batches(planned_batches, expected_case_ids=all_case_ids)
            state["batch_plan_paths"][f"epoch_{epoch:03d}"] = str(
                getattr(self.data_loader, "batch_plan_path", "") or ""
            )
            _write_yaml_atomic(state_path, state)
            for batch_index, planned_batch in enumerate(batches, start=1):
                _raise_if_cancelled()
                batch_key = f"epoch_{epoch:03d}:batch_{batch_index:03d}"
                completed = state["completed_batches"].get(batch_key)
                if request.resume and isinstance(completed, dict):
                    current_refs = str(completed["after_harness_refs_path"])
                    working_retained_case_ids.update(
                        completed.get(
                            "retained_case_ids_after_batch",
                            completed.get("accepted_target_case_ids", []),
                        )
                    )
                    state["working_harness_refs_path"] = current_refs
                    continue

                if current_refs != source_selection_refs:
                    source_selection_refs = current_refs
                    source_passing_case_ids = self._source_passing_case_ids(all_cases, current_refs, prior_eval_refs)
                batch = [
                    case
                    for case in planned_batch
                    if str(case.get("case_id", "") or "") not in source_passing_case_ids
                ]
                if not batch:
                    state["completed_batches"][batch_key] = {
                        "epoch": epoch,
                        "batch_index": batch_index,
                        "source_eval_ref_path": "",
                        "analysis_ref_path": "",
                        "optimization_hypotheses_path": "",
                        "member_optimization_ref_path": "",
                        "before_harness_refs_path": current_refs,
                        "after_harness_refs_path": current_refs,
                        "candidate_gate_status": "skipped",
                        "candidate_gate_reason": "no_active_cases",
                        "accepted_target_case_ids": [],
                        "retained_case_ids_after_batch": sorted(working_retained_case_ids),
                    }
                    _write_yaml_atomic(state_path, state)
                    continue

                batch_dir = output_dir / "evaluations" / f"e{epoch:03d}" / f"b{batch_index:03d}"
                source_eval_ref = await self._source_evaluation(
                    cases=batch,
                    harness_refs_path=current_refs,
                    output_dir=batch_dir / "source",
                    dataset=dataset,
                    prior_eval_refs=prior_eval_refs,
                    batch_index=batch_index,
                    node_ref=epoch_node_ref,
                    on_event=on_event,
                )
                batch_before_refs = current_refs
                attempt_records: list[dict[str, Any]] = []
                accepted_target_case_ids: set[str] = set()
                last_member_ref = ""
                last_gate: dict[str, Any] | None = None
                analysis_ref = ""
                hypotheses_ref = ""
                analysis_refs: list[str] = []
                hypotheses_refs: list[str] = []
                last_analysis_issue_count = 0
                last_optimization_hypothesis_count = 0
                residual_eval_refs: list[str] = []
                attempted_issue_ids: set[str] = set()
                attempted_issue_signatures: set[str] = set()
                max_repair_rounds = max(
                    1,
                    int(self.config.member_optimizer.max_repair_rounds_per_batch),
                )
                attempt_index = 0
                analysis_round_index = 0
                repair_stop_reason = "repair_round_limit_reached"
                attempt_source_eval_ref = source_eval_ref
                repair_refs = current_refs
                repair_capabilities: list[dict[str, Any]] = []
                reuse_analysis = False
                source_case_scores = _eval_case_scores(source_eval_ref)
                _sync_retained_case_ids(
                    working_retained_case_ids,
                    source_case_scores,
                    passing_case_ids=_passing_case_ids(source_eval_ref),
                )
                active_cases = _cases_with_ids(
                    batch,
                    _nonpassing_case_ids(source_eval_ref),
                )

                while active_cases and attempt_index < max_repair_rounds:
                    _raise_if_cancelled()
                    analysis_round_index += 1
                    analysis_dir = (
                        batch_dir / "analysis"
                        if analysis_round_index == 1
                        else batch_dir / "residual_analyses" / f"r{analysis_round_index:03d}"
                    )
                    try:
                        analysis_ref = analysis_ref if reuse_analysis else await self._analyze(
                            eval_ref_path=attempt_source_eval_ref,
                            harness_refs_path=repair_refs,
                            output_dir=analysis_dir,
                            node_ref=epoch_node_ref,
                            source_stage=(
                                (
                                    "single_harness_batch"
                                    if analysis_round_index == 1
                                    else "single_harness_residual_repair"
                                )
                            ),
                            prior_candidate_feedback=_prior_candidate_feedback(state, active_cases),
                            on_event=on_event,
                        )
                        hypotheses_ref = compile_optimization_hypotheses(
                            analysis_ref_path=analysis_ref,
                            cases=active_cases,
                            output_path=analysis_dir / "optimization_hypotheses.yaml",
                        )
                    except AnalysisUnavailableError as exc:
                        if not exc.analysis_ref_path:
                            exc.analysis_ref_path = analysis_ref
                        analysis_ref = exc.analysis_ref_path
                        analysis_refs.append(analysis_ref)
                        state.setdefault("analysis_failures", []).append({
                            **exc.details(), "epoch": epoch, "batch_index": batch_index,
                            "source_eval_ref_path": attempt_source_eval_ref, "harness_refs_path": repair_refs,
                            "target_case_ids": [str(case["case_id"]) for case in active_cases],
                        })
                        repair_stop_reason = "analysis_unavailable"
                        break
                    reuse_analysis = False
                    analysis_refs.append(analysis_ref)
                    hypotheses_refs.append(hypotheses_ref)
                    hypotheses = load_optimization_hypotheses(hypotheses_ref)
                    issue_case_ids = _analysis_issue_case_ids(analysis_ref)
                    issue_signatures = _analysis_issue_signatures(analysis_ref)
                    last_analysis_issue_count = len(issue_case_ids)
                    last_optimization_hypothesis_count = len(hypotheses)
                    if not issue_case_ids or not hypotheses:
                        repair_stop_reason = (
                            "no_actionable_analysis_issues" if not issue_case_ids else "no_executable_hypotheses"
                        )
                        break
                    nonpassing_case_ids = _nonpassing_case_ids(attempt_source_eval_ref)
                    issue_queue: list[tuple[str | None, str]] = []
                    repeated_issue_ids: list[str] = []
                    known_issue_signatures = set(attempted_issue_signatures)
                    for hypothesis in hypotheses:
                        issue_id = str(hypothesis.get("source_issue_id", "") or "")
                        if not issue_id:
                            continue
                        target_case_ids = issue_case_ids.get(issue_id, set())
                        if target_case_ids and not (target_case_ids & nonpassing_case_ids):
                            continue
                        signature = issue_signatures.get(issue_id, issue_id)
                        if issue_id in attempted_issue_ids or signature in known_issue_signatures:
                            repeated_issue_ids.append(issue_id)
                            continue
                        issue_queue.append((issue_id, signature))
                        known_issue_signatures.add(signature)
                    if not issue_queue:
                        repair_stop_reason = "repeated_issue_detected" if repeated_issue_ids else "no_residual_issues"
                        break

                    refresh_residual_analysis = False
                    for issue_id, issue_signature in issue_queue:
                        _raise_if_cancelled()
                        if attempt_index >= max_repair_rounds:
                            break
                        attempt_index += 1
                        if issue_id:
                            attempted_issue_ids.add(issue_id)
                        attempted_issue_signatures.add(issue_signature)
                        attempt_dir = batch_dir / "attempts" / f"a{attempt_index:03d}"
                        before_attempt_refs = repair_refs
                        rejected_capabilities = _rejected_capabilities(state)
                        await emit(
                            on_event,
                            NodeStageEvent(
                                node_ref=epoch_node_ref,
                                stage=generate_stage_payload(1, 1, "running"),
                            ),
                        )
                        try:
                            member_ref = await model_usage_stage("optimize")(self.member_optimizer.optimize)(
                                eval_ref_path=attempt_source_eval_ref,
                                analysis_result_path=analysis_ref,
                                harness_refs_path=before_attempt_refs,
                                output_dir=str(output_dir / "member_optimizations"),
                                defer_publish=True,
                                rejected_capabilities=rejected_capabilities,
                                single_harness=True,
                                optimization_hypotheses_path=hypotheses_ref,
                                optimization_issue_ids=([issue_id] if issue_id else None),
                                optimization_experience={
                                    "journal": list(state.get("optimization_journal", [])),
                                    "lever_scoreboard": dict(state.get("lever_scoreboard", {})),
                                },
                            )
                        except Exception as exc:
                            member_ref = str(attempt_dir / "generation_error.yaml")
                            _write_yaml_atomic(
                                Path(member_ref),
                                {
                                    "status": "generation_error",
                                    "candidate_generation_error": _safe_candidate_error(exc),
                                },
                            )
                            await emit(
                                on_event,
                                NodeStageEvent(
                                    node_ref=epoch_node_ref,
                                    stage=generate_stage_payload(
                                        1, 1, "error", error=_safe_candidate_error(exc)["message"]
                                    ),
                                ),
                            )
                            raise
                        member_info = _read_yaml(member_ref)
                        generation_error = member_info.get("candidate_generation_error")
                        await emit(
                            on_event,
                            NodeStageEvent(
                                node_ref=epoch_node_ref,
                                stage=generate_stage_payload(
                                    1,
                                    1,
                                    "error" if generation_error else "done",
                                    error=str(generation_error) if generation_error else None,
                                ),
                            ),
                        )
                        candidate_refs = str(member_info.get("optimized_harness_refs_path", "") or before_attempt_refs)
                        capabilities = _candidate_capabilities(member_info)
                        capabilities = _merge_repair_capabilities(repair_capabilities, capabilities)
                        gate = await self._candidate_gate(
                            cases=active_cases,
                            source_eval_ref=attempt_source_eval_ref,
                            analysis_ref=analysis_ref,
                            before_harness_refs_path=before_attempt_refs,
                            candidate_harness_refs_path=candidate_refs,
                            member_status=str(member_info.get("status", "") or ""),
                            capabilities=capabilities,
                            output_dir=_candidate_evaluation_output_dir(
                                optimization_output_dir=output_dir,
                                epoch=epoch,
                                batch_index=batch_index,
                                attempt_index=attempt_index,
                                candidate_index=1,
                            ),
                            dataset=dataset,
                            node_ref=epoch_node_ref,
                            on_event=on_event,
                        )
                        if member_info.get("candidate_generation_error"):
                            gate["candidate_generation_error"] = member_info["candidate_generation_error"]
                        primary_accepted = bool(gate["accepted"])
                        gate.update(
                            {
                                "epoch": epoch,
                                "batch_index": batch_index,
                                "batch_attempt_index": attempt_index,
                                "repair_round_index": attempt_index,
                                "analysis_round_index": analysis_round_index,
                                "source_issue_id": issue_id or "",
                                "source_issue_signature": issue_signature,
                                "member_optimization_ref_path": member_ref,
                                "primary_gate_accepted": primary_accepted,
                                "primary_gate_reason": str(gate.get("reason", "")),
                                "evaluation_input_mode": "original_task",
                            }
                        )
                        if primary_accepted:
                            # The complete repair chain is one provisional change.
                            gate["before_harness_refs_path"] = current_refs
                            gate["status"] = "provisional"
                            gate["reason"] = "candidate_passed_batch_gate_pending_epoch_checkpoint"
                            current_refs = candidate_refs
                            accepted_target_case_ids.update(
                                str(case_id) for case_id in gate.get("target_case_ids", []) if str(case_id)
                            )
                        _persist_promotion(
                            member_ref,
                            (candidate_refs if candidate_refs != before_attempt_refs else ""),
                            gate,
                        )
                        state["candidate_gates"].append(gate)
                        _refresh_optimization_experience(state, output_dir)
                        attempt_record = {
                            "attempt_index": attempt_index,
                            "analysis_round_index": analysis_round_index,
                            "source_issue_id": issue_id or "",
                            "source_issue_signature": issue_signature,
                            "source_eval_ref_path": attempt_source_eval_ref,
                            "analysis_ref_path": analysis_ref,
                            "optimization_hypotheses_path": hypotheses_ref,
                            "member_optimization_ref_path": member_ref,
                            "before_harness_refs_path": before_attempt_refs,
                            "after_harness_refs_path": current_refs,
                            "candidate_gate_status": gate["status"],
                            "candidate_gate_reason": gate["reason"],
                            "accepted_target_case_ids": (
                                list(gate.get("target_case_ids", [])) if primary_accepted else []
                            ),
                            "completed_target_case_ids": [],
                            "residual_case_ids": [],
                            "residual_eval_ref_path": "",
                        }
                        attempt_records.append(attempt_record)
                        last_member_ref = member_ref
                        last_gate = gate
                        if not primary_accepted:
                            if _candidate_can_continue_locally(gate, active_cases):
                                repair_refs = candidate_refs
                                repair_capabilities = capabilities
                                attempt_source_eval_ref = str(gate["candidate_eval_ref_path"])
                            if _candidate_failure_supports_repair(gate):
                                # A completed candidate evaluation is new causal
                                # evidence. Re-open this issue inside the bounded
                                # repair budget so Analyzer can preserve progress or
                                # move an available-but-unapplied capability to a
                                # stronger runtime surface.
                                if issue_id:
                                    attempted_issue_ids.discard(issue_id)
                                attempted_issue_signatures.discard(issue_signature)
                                reuse_analysis = (
                                    _is_operational_repair(gate)
                                    and repair_refs == before_attempt_refs
                                )
                                refresh_residual_analysis = True
                                break
                            continue

                        residual_eval_ref = await self._evaluate(
                            cases=batch,
                            harness_refs_path=current_refs,
                            output_dir=attempt_dir / "residual_source",
                            dataset=dataset,
                            node_ref=epoch_node_ref,
                            on_event=on_event,
                        )
                        residual_eval_refs.append(residual_eval_ref)
                        residual_scores = _eval_case_scores(residual_eval_ref)
                        completed_case_ids = _passing_case_ids(residual_eval_ref)
                        _sync_retained_case_ids(
                            working_retained_case_ids,
                            residual_scores,
                            passing_case_ids=completed_case_ids,
                        )
                        residual_case_ids = _nonpassing_case_ids(residual_eval_ref)
                        attempt_record.update(
                            {
                                "completed_target_case_ids": sorted(
                                    set(gate.get("target_case_ids", [])) & completed_case_ids
                                ),
                                "residual_case_ids": sorted(residual_case_ids),
                                "residual_eval_ref_path": residual_eval_ref,
                            }
                        )
                        active_cases = _cases_with_ids(
                            batch,
                            residual_case_ids,
                        )
                        attempt_source_eval_ref = residual_eval_ref
                        repair_refs = current_refs
                        repair_capabilities = []
                        refresh_residual_analysis = True
                        if not active_cases:
                            repair_stop_reason = "all_batch_cases_completed"
                        break

                    if not active_cases:
                        break
                    if refresh_residual_analysis:
                        continue
                    repair_stop_reason = (
                        "repeated_issue_detected" if repeated_issue_ids else "issue_queue_exhausted_without_acceptance"
                    )
                    break

                if active_cases and attempt_index >= max_repair_rounds:
                    repair_stop_reason = "repair_round_limit_reached"
                elif not active_cases and repair_stop_reason != "all_batch_cases_completed":
                    repair_stop_reason = "all_batch_cases_completed"

                batch_accepted = bool(accepted_target_case_ids)
                batch_gate_status = (
                    "provisional" if batch_accepted else str((last_gate or {}).get("status", "not_generated"))
                )
                batch_gate_reason = (
                    "candidate_passed_batch_gate_pending_epoch_checkpoint"
                    if batch_accepted
                    else str((last_gate or {}).get("reason", repair_stop_reason))
                )
                state["working_harness_refs_path"] = current_refs
                state["completed_batches"][batch_key] = {
                    "epoch": epoch,
                    "batch_index": batch_index,
                    "source_eval_ref_path": source_eval_ref,
                    "source_evidence": _read_yaml(Path(source_eval_ref)).get("source_evidence", {}),
                    "analysis_ref_path": analysis_ref,
                    "optimization_hypotheses_path": hypotheses_ref,
                    "analysis_ref_paths": analysis_refs,
                    "optimization_hypotheses_paths": hypotheses_refs,
                    "residual_eval_ref_paths": residual_eval_refs,
                    "repair_round_count": attempt_index,
                    "last_analysis_issue_count": last_analysis_issue_count,
                    "last_optimization_hypothesis_count": last_optimization_hypothesis_count,
                    "max_repair_rounds": max_repair_rounds,
                    "repair_stop_reason": repair_stop_reason,
                    "residual_case_ids": sorted(
                        str(case.get("case_id", "") or "")
                        for case in active_cases
                        if str(case.get("case_id", "") or "")
                    ),
                    "member_optimization_ref_path": last_member_ref,
                    "candidate_attempts": attempt_records,
                    "before_harness_refs_path": batch_before_refs,
                    "after_harness_refs_path": current_refs,
                    "candidate_gate_status": batch_gate_status,
                    "candidate_gate_reason": batch_gate_reason,
                    "accepted_target_case_ids": sorted(accepted_target_case_ids),
                    "retained_case_ids_after_batch": sorted(working_retained_case_ids),
                }
                _write_yaml_atomic(state_path, state)
                await emit(on_event, progress_event(state, total_iterations=total_iterations))

            epoch_provisional_gates = [
                gate
                for gate in state["candidate_gates"]
                if int(gate.get("epoch", 0) or 0) == epoch and gate.get("status") == "provisional"
            ]
            provisional_target_case_ids: set[str] = set()
            for gate in epoch_provisional_gates:
                provisional_target_case_ids.update(
                    str(case_id) for case_id in gate.get("target_case_ids", []) if str(case_id)
                )
            best_score = _number(state.get("best_score"))
            previous_best_eval_ref = str(state.get("best_eval_ref_path", "") or "")
            if best_score is not None and not epoch_provisional_gates:
                checkpoint = {
                    "epoch": epoch,
                    "score": None,
                    "eval_ref_path": "",
                    "harness_refs_path": epoch_start_refs,
                    "evaluation_input_mode": "not_evaluated",
                    "status": "unchanged",
                    "previous_best_score": best_score,
                    "previous_best_eval_ref_path": previous_best_eval_ref,
                    "regressed_best_case_ids": [],
                    "failed_retention_case_ids": [],
                    "failed_case_ids": [],
                    "failed_target_case_ids": [],
                    "failed_machine_evidence": [],
                    "error_case_ids": [],
                    "retained_candidate_action_ids": [],
                    "removed_candidate_action_ids": [],
                    "selected_harness_refs_path": epoch_start_refs,
                    "post_checkpoint_replay_performed": False,
                    "promotion_applied": False,
                    "promotion_reason": "no_provisional_harness_change",
                    "full_evaluation_skipped_reason": "no_retained_harness_change",
                    "noop_initial_score_seed": False,
                    "before_harness_refs_path": epoch_start_refs,
                }
                state["epoch_checkpoints"].append(checkpoint)
                current_refs = epoch_start_refs
                state["best_score"] = best_score
                state["best_harness_refs_path"] = epoch_start_refs
                state["retained_case_ids"] = sorted(epoch_start_retained_case_ids)
                state["current_harness_refs_path"] = epoch_start_refs
                state["working_harness_refs_path"] = epoch_start_refs
                state["active_epoch"] = 0
                _refresh_optimization_experience(state, output_dir)
                _write_yaml_atomic(state_path, state)
                await emit(on_event, epoch_node_event(state, checkpoint))
                await emit(on_event, progress_event(state, total_iterations=total_iterations))
                continue

            full_eval_ref = await self._evaluate(
                cases=all_cases,
                harness_refs_path=current_refs,
                output_dir=output_dir / "evaluations" / f"e{epoch:03d}" / "full",
                case_concurrency=self.config.scheduling.full_evaluation_concurrency,
                dataset=dataset,
                node_ref=epoch_node_ref,
                on_event=on_event,
            )
            full_score = _eval_score(full_eval_ref)
            checkpoint = {
                "epoch": epoch,
                "score": full_score,
                "eval_ref_path": full_eval_ref,
                "harness_refs_path": current_refs,
                "evaluation_input_mode": "original_task",
            }
            full_case_scores = _eval_case_scores(full_eval_ref)
            full_passing_case_ids = _passing_case_ids(full_eval_ref)
            full_failed_case_ids = sorted(set(full_case_scores) - full_passing_case_ids)
            previous_best_case_scores = _eval_case_scores(previous_best_eval_ref) if previous_best_eval_ref else {}
            regressed_best_case_ids = []
            for case_id in state.get("retained_case_ids", []):
                previous_score = previous_best_case_scores.get(case_id)
                if previous_score is not None and full_case_scores.get(case_id, 0.0) < previous_score:
                    regressed_best_case_ids.append(case_id)
            regressed_best_case_ids.sort()
            failed_retention_case_ids = sorted(
                case_id for case_id in working_retained_case_ids if case_id not in full_passing_case_ids
            )
            failed_target_case_ids = sorted(
                case_id for case_id in provisional_target_case_ids if case_id not in full_passing_case_ids
            )
            full_failed_machine_evidence = _failed_machine_evidence(full_eval_ref)
            full_error_case_ids = _error_case_ids(full_eval_ref)
            gate_selections = [
                _select_gate_from_epoch_checkpoint(
                    gate,
                    full_eval_ref=full_eval_ref,
                    error_case_ids=full_error_case_ids,
                    machine_evidence_case_ids=_machine_evidence_case_ids(full_failed_machine_evidence),
                )
                for gate in epoch_provisional_gates
            ]
            retained_gates = []
            removed_gates = []
            for gate, selection in zip(epoch_provisional_gates, gate_selections, strict=True):
                if selection["retained"]:
                    retained_gates.append(gate)
                else:
                    removed_gates.append(gate)
            selected_refs = current_refs
            checkpoint_status = (
                "verified_with_inconclusive_cases"
                if full_error_case_ids or full_failed_machine_evidence
                else "verified"
            )
            if retained_gates and removed_gates:
                selected_refs = _materialize_checkpoint_filtered_harness(
                    output_dir=output_dir,
                    epoch=epoch,
                    base_harness_refs_path=epoch_start_refs,
                    replayed_harness_refs_path=current_refs,
                    retained_gates=retained_gates,
                    removed_gates=removed_gates,
                    full_eval_ref_path=full_eval_ref,
                )
                checkpoint_status = "filtered"
            elif retained_gates and failed_retention_case_ids:
                checkpoint_status = "verified_with_unrelated_failures"
            elif not retained_gates and epoch_provisional_gates:
                checkpoint_status = "rejected"
            elif failed_retention_case_ids:
                checkpoint_status = "rejected"

            # The filtered artifact is the one that may be promoted, so it —
            # not the pre-filter cumulative replay — must carry the trusted
            # score. Unfiltered epochs reuse the full replay unchanged.
            performed_selected_replay = selected_refs != current_refs
            if performed_selected_replay:
                selected_eval_ref = await self._evaluate(
                    cases=all_cases,
                    harness_refs_path=selected_refs,
                    output_dir=output_dir / "evaluations" / f"e{epoch:03d}" / "selected_full",
                    case_concurrency=self.config.scheduling.full_evaluation_concurrency,
                    dataset=dataset,
                    node_ref=epoch_node_ref,
                    on_event=on_event,
                )
                selected_payload = _read_yaml(selected_refs)
                checkpoint_filter = selected_payload.get("checkpoint_filter")
                if isinstance(checkpoint_filter, dict):
                    checkpoint_filter["post_checkpoint_replay_performed"] = True
                    checkpoint_filter["selected_eval_ref_path"] = selected_eval_ref
                    _write_yaml_atomic(Path(selected_refs), selected_payload)
            else:
                selected_eval_ref = full_eval_ref
            selected_score = _eval_score(selected_eval_ref)

            if performed_selected_replay:
                selected_errors = _error_case_ids(selected_eval_ref)
                selected_machine_failures = _machine_evidence_case_ids(_failed_machine_evidence(selected_eval_ref))
                replay_selections = [
                    _select_gate_from_epoch_checkpoint(
                        gate, full_eval_ref=selected_eval_ref,
                        error_case_ids=selected_errors, machine_evidence_case_ids=selected_machine_failures,
                    ) if gate in retained_gates else selection
                    for gate, selection in zip(epoch_provisional_gates, gate_selections, strict=True)
                ]
                retained_replay_failed = False
                for gate, selection in zip(epoch_provisional_gates, replay_selections, strict=True):
                    if gate in retained_gates and not selection["retained"]:
                        retained_replay_failed = True
                        break
                if retained_replay_failed:
                    # A second pruning pass would create yet another unverified package.
                    replay_selections = [dict(selection, retained=False, reason="filtered_harness_failed_replay")
                                         for selection in replay_selections]
                    retained_gates = []
                    removed_gates = list(epoch_provisional_gates)
                    checkpoint_status = "rejected"
                gate_selections = replay_selections

            checkpoint.update(
                {
                    "status": checkpoint_status,
                    "previous_best_score": best_score,
                    "previous_best_eval_ref_path": previous_best_eval_ref,
                    "regressed_best_case_ids": regressed_best_case_ids,
                    "failed_retention_case_ids": failed_retention_case_ids,
                    "failed_case_ids": full_failed_case_ids,
                    "failed_target_case_ids": failed_target_case_ids,
                    "failed_machine_evidence": full_failed_machine_evidence,
                    "error_case_ids": sorted(full_error_case_ids),
                    "retained_candidate_action_ids": _capability_action_ids(retained_gates),
                    "removed_candidate_action_ids": _capability_action_ids(removed_gates),
                    "selected_harness_refs_path": (selected_refs if retained_gates else epoch_start_refs),
                    "post_checkpoint_replay_performed": performed_selected_replay,
                }
            )
            state["epoch_checkpoints"].append(checkpoint)
            # Candidate-local retention alone cannot promote a Harness
            # version: the final selected artifact must also be globally
            # non-regressing against the previous best.
            if retained_gates:
                promotable, promotion_reason = _globally_promotable(
                    selected_eval_ref=selected_eval_ref,
                    previous_best_eval_ref=previous_best_eval_ref,
                    previous_best_score=best_score,
                )
                protected_case_ids = set(epoch_start_retained_case_ids) | (
                    set(working_retained_case_ids) - provisional_target_case_ids
                )
                if promotable and protected_case_ids - _passing_case_ids(selected_eval_ref):
                    promotable, promotion_reason = False, "protected_case_regressed"
                elif promotable and (_error_case_ids(selected_eval_ref) or _failed_machine_evidence(selected_eval_ref)):
                    promotable, promotion_reason = False, "selected_evaluation_inconclusive"
            else:
                promotable, promotion_reason = False, ""
            checkpoint["promotion_applied"] = promotable
            checkpoint["promotion_reason"] = promotion_reason
            checkpoint["noop_initial_score_seed"] = bool(
                not epoch_provisional_gates and checkpoint_status == "verified" and best_score is None
            )
            if promotable or checkpoint["noop_initial_score_seed"]:
                # The promoted checkpoint describes the final artifact and its
                # own verified evaluation, not the pre-filter cumulative replay.
                checkpoint["score"] = selected_score
                checkpoint["eval_ref_path"] = selected_eval_ref
                checkpoint["harness_refs_path"] = selected_refs
                current_refs = selected_refs
                state["best_score"] = selected_score
                state["best_eval_ref_path"] = selected_eval_ref
                state["best_harness_refs_path"] = current_refs
                state["retained_case_ids"] = sorted(_passing_case_ids(selected_eval_ref))
                if not epoch_provisional_gates:
                    state["baseline_score"] = selected_score
                    state["baseline_eval_ref_path"] = selected_eval_ref
            else:
                current_refs = epoch_start_refs
                state["best_score"] = epoch_start_score
                state["best_harness_refs_path"] = epoch_start_refs
                state["retained_case_ids"] = sorted(epoch_start_retained_case_ids)
            for gate, selection in zip(
                epoch_provisional_gates,
                gate_selections,
                strict=True,
            ):
                retained = bool(selection["retained"])
                gate["accepted"] = retained
                gate["status"] = "accepted" if retained else "rejected"
                gate["reason"] = str(selection["reason"])
                gate["failure_class"] = str(selection.get("failure_class", ""))
                gate["epoch_checkpoint_outcome"] = {
                    **selection,
                    "status": "retained" if retained else "removed",
                    "eval_ref_path": full_eval_ref,
                    "selected_harness_refs_path": (selected_refs if retained else ""),
                    "post_checkpoint_replay_performed": performed_selected_replay,
                    "promotion_applied": promotable,
                    "promotion_reason": promotion_reason,
                }
                _persist_promotion(
                    str(gate.get("member_optimization_ref_path", "")),
                    str(gate.get("candidate_harness_refs_path", "")),
                    gate,
                )
                completed = state["completed_batches"].get(f"epoch_{epoch:03d}:batch_{int(gate['batch_index']):03d}")
                if isinstance(completed, dict):
                    completed["candidate_gate_status"] = gate["status"]
                    completed["candidate_gate_reason"] = gate["reason"]
                    _update_batch_attempt_record(completed, gate)
            state["current_harness_refs_path"] = str(state["best_harness_refs_path"])
            state["working_harness_refs_path"] = str(state["best_harness_refs_path"])
            state["active_epoch"] = 0
            checkpoint["before_harness_refs_path"] = epoch_start_refs
            checkpoint["selected_harness_refs_path"] = current_refs
            _refresh_optimization_experience(state, output_dir)
            _write_yaml_atomic(state_path, state)
            await emit(on_event, epoch_node_event(state, checkpoint))
            await emit(on_event, progress_event(state, total_iterations=total_iterations))

        _refresh_optimization_experience(state, output_dir)
        _ensure_final_publication(state=state, output_dir=output_dir)
        state["status"] = "completed"
        _write_yaml_atomic(state_path, state)
        _write_yaml_atomic(report_path, _build_report(state, dataset))
        return _result_from_state(state, state_path, report_path)

    def _evaluation_context(
        self, cases: list[dict[str, Any]], harness_refs_path: str,
        baseline_contexts: dict[str, BaselineJudgeContext] | None = None,
    ) -> dict[str, Any]:
        adapter_config = getattr(self.evaluator, "config", None)
        if isinstance(adapter_config, EvaluatorConfig):
            adapter_config = evaluator_protocol_config(adapter_config)
        context = evaluation_context(
            harness_refs_path=harness_refs_path,
            evaluator_config={
                "config": evaluator_protocol_config(self.config.evaluator),
                "adapter": f"{type(self.evaluator).__module__}.{type(self.evaluator).__qualname__}",
                "adapter_config": adapter_config,
                **_llm_judge_protocol(self.config.evaluator),
            },
            cases=cases,
        )
        if baseline_contexts:
            context["baseline_contexts"] = {str(case["case_id"]): baseline_contexts[str(case["case_id"])].fingerprint
                                             for case in cases}
        return context

    evaluation_context = _evaluation_context

    def _source_passing_case_ids(
        self, cases: list[dict[str, Any]], harness_refs_path: str, prior_eval_refs: list[str],
    ) -> set[str]:
        selected = matching_cases(prior_eval_refs, self._evaluation_context(cases, harness_refs_path))
        passing_by_ref = {path: _passing_case_ids(path) for path in {path for path, _ in selected.values()}}
        return {case_id for case_id, (path, _) in selected.items() if case_id in passing_by_ref[path]}

    async def _source_evaluation(
        self,
        *,
        cases: list[dict[str, Any]],
        harness_refs_path: str,
        output_dir: Path,
        dataset: DatasetArtifact,
        prior_eval_refs: list[str],
        batch_index: int,
        node_ref: str,
        on_event: OnEvent | None,
    ) -> str:
        context = self._evaluation_context(cases, harness_refs_path)
        existing = output_dir / "eval_ref.yaml"
        if _eval_ref_complete(existing):
            if _read_yaml(existing).get("evaluation_context") != context:
                raise ValueError("source evaluation inputs changed; start a new run instead of reusing old analysis")
            result = str(existing)
        else:
            selected = matching_cases(prior_eval_refs, context)
            reused = set(selected)
            missing = [case for case in cases if str(case["case_id"]) not in selected]
            if not selected:
                return await self._evaluate(
                    cases=cases,
                    harness_refs_path=harness_refs_path,
                    output_dir=output_dir,
                    dataset=dataset,
                    node_ref=node_ref,
                    on_event=on_event,
                )
            if missing:
                fresh_ref = await self._evaluate(
                    cases=missing,
                    harness_refs_path=harness_refs_path,
                    output_dir=output_dir / "fresh",
                    dataset=dataset,
                    node_ref=node_ref,
                    on_event=on_event,
                )
                # Fresh infra failures are preserved, not replaced with older favorable scores.
                for case in _read_yaml(Path(fresh_ref)).get("cases", []):
                    selected[str(case["case_id"])] = (fresh_ref, case)
            result = await materialize_source(
                cases=cases,
                selected=selected,
                output_dir=output_dir,
                harness_refs_path=harness_refs_path,
                context=context,
                reused_case_ids=reused,
            )
        provenance = _read_yaml(Path(result)).get("source_evidence", {})
        if provenance.get("reused_case_ids"):
            await emit(
                on_event,
                NodeStageEvent(
                    node_ref=node_ref,
                    stage=source_reuse_stage_payload(
                        batch_index=batch_index,
                        total_cases=len(cases),
                        score=_eval_score(result),
                        eval_ref_path=result,
                        provenance=provenance,
                    ),
                ),
            )
        return result

    @model_usage_stage("evaluate")
    async def _evaluate(
        self,
        *,
        cases: list[dict[str, Any]],
        harness_refs_path: str,
        output_dir: Path,
        dataset: DatasetArtifact,
        node_ref: str = "h0",
        on_event: OnEvent | None = None,
        case_concurrency: int = 1,
        baseline_contexts: dict[str, BaselineJudgeContext] | None = None,
    ) -> str:
        if baseline_contexts is not None:
            for case in cases:
                baseline_contexts[str(case["case_id"])].validate(case)
        context = self._evaluation_context(cases, harness_refs_path, baseline_contexts)
        existing = output_dir / "eval_ref.yaml"
        if _eval_ref_complete(existing):
            if _read_yaml(existing).get("evaluation_context") != context:
                raise ValueError("evaluation inputs changed; use a new run to preserve existing results")
            return str(existing)

        # Bind partial evaluator resumes to the same model/Judge/Harness too.
        context_path = output_dir / "evaluation_context.yaml"
        if context_path.is_file() and _read_yaml(context_path) != context:
            raise ValueError("partial evaluation inputs changed; use a new run")
        if not context_path.is_file() and any((output_dir / "cases").glob("*/result.json")):
            raise ValueError("partial evaluation provenance missing; use a new run")
        _write_yaml_atomic(context_path, context)

        async def emit_case_stage(payload: dict[str, Any]) -> None:
            await emit(
                on_event,
                NodeStageEvent(
                    node_ref=node_ref,
                    stage=case_stage_payload(
                        int(payload.get("case_index", 0)),
                        int(payload.get("total_cases", 0)),
                        str(payload.get("status") or "running"),
                        case_id=str(payload.get("case_id") or "") or None,
                        score=payload.get("score"),
                        completed_cases=payload.get("completed_cases"),
                    ),
                ),
            )

        # External benchmark adapters may still implement the original signature.
        parameters = inspect.signature(self.evaluator.evaluate_batch).parameters
        supports_stages = "on_case_stage" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )
        stage_kwargs = {"on_case_stage": emit_case_stage} if supports_stages and on_event is not None else {}
        if baseline_contexts is not None:
            if "baseline_contexts" not in parameters:
                raise ValueError("evaluator does not support baseline-aware candidate judging")
            stage_kwargs["baseline_contexts"] = {
                str(case["case_id"]): baseline_contexts[str(case["case_id"])] for case in cases
            }
        if "case_concurrency" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        ):
            stage_kwargs["case_concurrency"] = case_concurrency
        result = await self.evaluator.evaluate_batch(
            cases=cases,
            team_skill_ref_path="",
            harness_refs_path=harness_refs_path,
            output_dir=str(output_dir),
            dataset=dataset,
            **stage_kwargs,
        )
        if context != self._evaluation_context(cases, harness_refs_path, baseline_contexts):
            raise ValueError("evaluation inputs changed during execution; results cannot be reused")
        if baseline_contexts is not None:
            for case in cases:
                baseline_contexts[str(case["case_id"])].validate(case)
        stamp_evaluation(result, context)
        return result

    evaluate = _evaluate

    @model_usage_stage("analyze")
    async def _analyze(
        self,
        *,
        eval_ref_path: str,
        harness_refs_path: str,
        output_dir: Path,
        source_stage: str = "single_harness_batch",
        prior_candidate_feedback: dict[str, Any] | None = None,
        node_ref: str = "h0",
        on_event: OnEvent | None = None,
    ) -> str:
        existing = output_dir / "analysis_ref.yaml"
        attempts = [existing, *sorted(output_dir.glob("retry_*/analysis_ref.yaml"))]
        for path in reversed(attempts):
            if path.is_file():
                analysis = load_analysis_ref(path)
                if not analysis.diagnosis_incomplete or analysis.issues:
                    return str(path)
        if existing.is_file():
            # Resume retries failed diagnosis without overwriting its evidence.
            index = 1
            while (output_dir / f"retry_{index:03d}").exists():
                index += 1
            output_dir = output_dir / f"retry_{index:03d}"
        await emit(on_event, NodeStageEvent(node_ref=node_ref, stage=analysis_stage_payload("running")))
        try:
            result = await self.analyzer.analyze(
                EvaluationResultAnalysisInvocation(
                    eval_ref_path=eval_ref_path,
                    case_results_dir=str(Path(eval_ref_path).parent / "cases"),
                    case_traces_dir=str(Path(eval_ref_path).parent / "cases"),
                    team_skill_ref_path="",
                    harness_refs_path=harness_refs_path,
                    output_dir=str(output_dir),
                    source_stage=source_stage,
                    prior_candidate_feedback=dict(prior_candidate_feedback or {}),
                )
            )
            load_analysis_ref(result).require_usable()
        except Exception as exc:
            await emit(
                on_event,
                NodeStageEvent(
                    node_ref=node_ref,
                    stage=analysis_stage_payload("error", error=_safe_candidate_error(exc)["message"]),
                ),
            )
            raise
        await emit(on_event, NodeStageEvent(node_ref=node_ref, stage=analysis_stage_payload("done")))
        return result

    analyze = _analyze

    async def _candidate_gate(
        self,
        *,
        cases: list[dict[str, Any]],
        source_eval_ref: str,
        analysis_ref: str = "",
        before_harness_refs_path: str,
        candidate_harness_refs_path: str,
        member_status: str,
        capabilities: list[dict[str, Any]],
        output_dir: Path,
        dataset: DatasetArtifact,
        frozen_target_case_ids: set[str] | None = None,
        node_ref: str | None = None,
        on_event: OnEvent | None = None,
        baseline_contexts: dict[str, BaselineJudgeContext] | None = None,
    ) -> dict[str, Any]:
        original_source_score = _eval_score(source_eval_ref)
        base = {
            "source_eval_ref_path": source_eval_ref,
            "paired_source_eval_ref_path": source_eval_ref,
            "candidate_eval_ref_path": "",
            "before_harness_refs_path": before_harness_refs_path,
            "candidate_harness_refs_path": candidate_harness_refs_path,
            "original_source_score": original_source_score,
            "source_score": original_source_score,
            "candidate_score": None,
            "score_delta": None,
            "capabilities": capabilities,
        }
        if _eval_has_errors(source_eval_ref):
            return {
                **base,
                "accepted": False,
                "status": "inconclusive",
                "reason": "source_gate_inconclusive_due_to_error_cases",
            }
        if member_status not in {"success", "partial_success"}:
            return {
                "accepted": False,
                "status": "rejected",
                "reason": f"member_optimization_status_{member_status or 'unknown'}",
                **base,
            }
        if candidate_harness_refs_path == before_harness_refs_path:
            return {
                "accepted": False,
                "status": "rejected",
                "reason": "member_optimizer_produced_no_candidate",
                **base,
            }
        fallback_target_case_ids = _nonpassing_case_ids(source_eval_ref)
        if not fallback_target_case_ids:
            fallback_target_case_ids = {
                str(case.get("case_id", "") or "") for case in cases if str(case.get("case_id", "") or "")
            }
        batch_case_ids = {str(case.get("case_id", "") or "") for case in cases if str(case.get("case_id", "") or "")}
        target_case_ids = (
            _capability_target_case_ids(
                capabilities,
                fallback_target_case_ids=fallback_target_case_ids,
            )
            & batch_case_ids
        )
        if frozen_target_case_ids is not None:
            target_case_ids = set(frozen_target_case_ids) & batch_case_ids
        if not target_case_ids:
            target_case_ids = set(fallback_target_case_ids) & batch_case_ids
        inconclusive_source_target_case_ids = sorted(_error_case_ids(source_eval_ref) & target_case_ids)
        if inconclusive_source_target_case_ids:
            return {
                **base,
                "accepted": False,
                "status": "inconclusive",
                "reason": "source_gate_inconclusive_due_to_error_cases",
                "target_case_ids": sorted(target_case_ids),
                "inconclusive_source_target_case_ids": inconclusive_source_target_case_ids,
            }
        non_target_case_ids = batch_case_ids - target_case_ids
        _, task_acceptance_contracts = _bind_task_acceptance_contracts(
            cases,
            analysis_ref=analysis_ref,
            target_case_ids=target_case_ids,
        )
        # A candidate owns only the cases attributed to its action. Evaluating
        # unrelated batch cases here couples acceptance to independent solver
        # samples and makes later candidates progressively harder to accept.
        candidate_cases = [dict(case) for case in cases if str(case.get("case_id", "") or "") in target_case_ids]
        paired_source_eval_ref = source_eval_ref
        source_case_scores = _eval_case_scores(paired_source_eval_ref)
        source_target_score = _average_case_scores(source_case_scores, target_case_ids)
        candidate_eval_ref = await self._evaluate(
            cases=candidate_cases,
            harness_refs_path=candidate_harness_refs_path,
            output_dir=output_dir,
            dataset=dataset,
            node_ref=node_ref or "h0",
            on_event=on_event,
            baseline_contexts=baseline_contexts,
        )
        skipped_target_case_ids = sorted(_skipped_case_ids(candidate_eval_ref) & target_case_ids)
        if skipped_target_case_ids:
            return {
                **base,
                "accepted": False,
                "status": "inconclusive",
                "reason": "candidate_gate_inconclusive_due_to_infrastructure_skip",
                "candidate_eval_ref_path": candidate_eval_ref,
                "skipped_target_case_ids": skipped_target_case_ids,
            }
        candidate_case_scores = _eval_case_scores(candidate_eval_ref)
        if self.config.promotion.continuous:
            from .promotion_policy import complete_scores
            from openjiuwen.rsi.harness_rsi.evaluator.errors import EvaluationInfrastructureError

            try:
                source_case_scores = complete_scores(paired_source_eval_ref, batch_case_ids)
                candidate_case_scores = complete_scores(candidate_eval_ref, target_case_ids)
            except EvaluationInfrastructureError as exc:
                return {
                    **base, "accepted": False, "status": "inconclusive", "reason": "evaluation_invalid",
                    "candidate_eval_ref_path": candidate_eval_ref, "target_case_ids": sorted(target_case_ids),
                    "evaluation_error": str(exc),
                }
        source_native_signals = _eval_case_native_signals(paired_source_eval_ref)
        candidate_native_signals = _eval_case_native_signals(candidate_eval_ref)
        source_native_target_score = _average_case_scores(_native_case_scores(source_native_signals), target_case_ids)
        candidate_native_target_score = _average_case_scores(
            _native_case_scores(candidate_native_signals), target_case_ids
        )
        native_dimension_deltas_by_case, native_dimension_delta = _native_dimension_deltas(
            source_native_signals,
            candidate_native_signals,
            target_case_ids,
        )
        verifier_deltas_by_case = _verifier_deltas_by_case(
            paired_source_eval_ref,
            candidate_eval_ref,
            target_case_ids,
        )
        candidate_patch_excerpts_by_case = _candidate_patch_excerpts_by_case(
            candidate_eval_ref,
            target_case_ids,
        )
        candidate_target_score = _average_case_scores(candidate_case_scores, target_case_ids)
        target_score_delta = candidate_target_score - source_target_score
        source_score = source_target_score
        candidate_score = candidate_target_score
        score_delta = target_score_delta
        base.update(
            {
                "paired_source_eval_ref_path": paired_source_eval_ref,
                "source_score": source_score,
            }
        )
        source_non_target_score = _average_case_scores(
            source_case_scores,
            non_target_case_ids,
        )
        candidate_non_target_score = None
        non_target_score_delta = None
        expected_tools = _expected_runtime_names(capabilities, action_group="tool")
        invoked_tools_by_case = _invoked_tool_names_by_case(candidate_eval_ref)
        pre_edit_tools_by_case, first_edit_steps_by_case = _pre_edit_invoked_names_by_case(
            candidate_eval_ref, action_group="tool"
        )
        invoked_tools = sorted({name for names in invoked_tools_by_case.values() for name in names})
        expected_skills = _expected_runtime_names(capabilities, action_group="skill")
        invoked_skills_by_case = _invoked_skill_names_by_case(candidate_eval_ref)
        pre_edit_skills_by_case, skill_first_edit_steps_by_case = _pre_edit_invoked_names_by_case(
            candidate_eval_ref, action_group="skill"
        )
        for case_id, step in skill_first_edit_steps_by_case.items():
            current = first_edit_steps_by_case.get(case_id)
            if current is None or (step is not None and step < current):
                first_edit_steps_by_case[case_id] = step
        invoked_skills = sorted({name for names in invoked_skills_by_case.values() for name in names})
        later_edit_groups = set()
        for capability in capabilities:
            if capability.get("activation_phase") in {"post_diagnosis", "pre_submission"}:
                later_edit_groups.add(capability.get("action_group"))
        later_edit_usage = {}
        for group in ("tool", "skill"):
            if group in later_edit_groups:
                later_edit_usage[group] = _pre_edit_invoked_names_by_case(
                    candidate_eval_ref,
                    action_group=group,
                    allow_later_edit=True,
                )[0]

        missing_tool_invocations = _missing_capability_invocations(
            capabilities,
            action_group="tool",
            invoked_names_by_case=pre_edit_tools_by_case,
            later_edit_names_by_case=later_edit_usage.get("tool"),
            fallback_target_case_ids=fallback_target_case_ids,
            names_match=_tool_names_match,
        )
        missing_tools = sorted({item["runtime_name"] for item in missing_tool_invocations})
        missing_skill_invocations = _missing_capability_invocations(
            capabilities,
            action_group="skill",
            invoked_names_by_case=pre_edit_skills_by_case,
            later_edit_names_by_case=later_edit_usage.get("skill"),
            fallback_target_case_ids=fallback_target_case_ids,
            names_match=_skill_names_match,
        )
        inconclusive_capability_case_ids = inconclusive_capability_cases(
            candidate_eval_ref, [*missing_tool_invocations, *missing_skill_invocations],
        )
        unverified_capability_invocations = [
            dict(item) for item in [*missing_tool_invocations, *missing_skill_invocations]
            if item.get("target_case_id") in inconclusive_capability_case_ids
        ]
        missing_tool_invocations = [
            item for item in missing_tool_invocations
            if item.get("target_case_id") not in inconclusive_capability_case_ids
        ]
        missing_skill_invocations = [
            item for item in missing_skill_invocations
            if item.get("target_case_id") not in inconclusive_capability_case_ids
        ]
        missing_tools = sorted({item["runtime_name"] for item in missing_tool_invocations})
        missing_skills = sorted({item["runtime_name"] for item in missing_skill_invocations})
        failed_machine_evidence = _failed_machine_evidence(candidate_eval_ref)
        min_target_delta = (self.config.promotion.min_improvement if self.config.promotion.continuous
                            else float(self.config.member_optimizer.candidate_min_target_behavior_delta))
        failing_target_case_ids = sorted(target_case_ids if self.config.promotion.continuous
                                         else set(target_case_ids) - _passing_case_ids(paired_source_eval_ref))
        improved_target_case_ids = []
        for case_id in failing_target_case_ids:
            margin = min_target_delta
            if self.config.promotion.continuous:
                margin += 1e-9
            candidate_score = candidate_case_scores.get(case_id, 0.0)
            source_score = source_case_scores.get(case_id, 0.0)
            if candidate_score > source_score + margin:
                improved_target_case_ids.append(case_id)
        improved_target_case_ids = sorted(improved_target_case_ids)
        unimproved_target_case_ids = sorted(set(failing_target_case_ids) - set(improved_target_case_ids))
        regressed_target_case_ids = sorted(
            case_id
            for case_id in target_case_ids
            if candidate_case_scores.get(case_id, 0.0) < source_case_scores.get(case_id, 0.0)
        )
        partial_progress_target_case_ids = sorted(
            case_id for case_id, delta in verifier_deltas_by_case.items() if bool(delta.get("partial_progress"))
        )
        verifier_progress_target_case_ids = sorted(
            case_id
            for case_id, delta in verifier_deltas_by_case.items()
            if delta.get("newly_passed_fail_to_pass") or delta.get("newly_passed_atomic_checks")
        )
        target_improved = bool(failing_target_case_ids) and (
            not unimproved_target_case_ids and not regressed_target_case_ids
        )
        if self.config.promotion.continuous:
            from .promotion_policy import targets_improved

            target_improved = targets_improved(
                candidate_case_scores, source_case_scores, target_case_ids, self.config.promotion.min_improvement,
            )
        regressed_non_target_case_ids: list[str] = []
        non_target_confirmation: dict[str, Any] = {
            "status": "not_evaluated",
            "reason": "candidate_gate_is_target_local",
            "case_count": len(non_target_case_ids),
        }
        accepted = (
            not _eval_has_errors(candidate_eval_ref)
            and target_improved
            and not missing_tools
            and not missing_skills
            and not failed_machine_evidence
            and not inconclusive_capability_case_ids
        )
        target_confirmation: dict[str, Any] = {
            "status": "not_needed",
            "reason": "primary_candidate_evaluation_is_natural",
            "case_count": len(target_case_ids),
            "confirmed": accepted,
            "capability_activation_mode": "natural",
        }

        retention: dict[str, Any] = {
            "status": "not_performed",
            "reason": "cross_case_retention_deferred_to_epoch_checkpoint",
            "case_count": 0,
            "retained": True,
        }
        reason = "candidate_improved_target_cases" if accepted else "candidate_did_not_improve_target_cases"
        if _eval_has_errors(candidate_eval_ref):
            reason = "candidate_gate_inconclusive_due_to_error_cases"
        elif inconclusive_capability_case_ids:
            reason = "candidate_capability_evidence_inconclusive"
        elif missing_tools:
            if _missing_invocations_were_late(
                missing_tool_invocations,
                invoked_tools_by_case,
                names_match=_tool_names_match,
            ):
                reason = "expected_tool_invoked_outside_activation_window"
            else:
                reason = "expected_tool_not_invoked_on_target_case"
        elif missing_skills:
            if _missing_invocations_were_late(
                missing_skill_invocations,
                invoked_skills_by_case,
                names_match=_skill_names_match,
            ):
                reason = "expected_skill_invoked_outside_activation_window"
            else:
                reason = "expected_skill_not_invoked_on_target_case"
        elif failed_machine_evidence:
            reason = "candidate_machine_evidence_failed"
        elif not target_improved:
            reason = (
                "candidate_made_partial_verifier_progress"
                if partial_progress_target_case_ids
                else "candidate_did_not_improve_target_cases"
            )

        failure_class = _classify_gate_failure(
            accepted=accepted,
            reason=reason,
            target_case_ids=target_case_ids,
            candidate_case_scores=candidate_case_scores,
            first_edit_steps_by_case=first_edit_steps_by_case,
            missing_skill_invocations=missing_skill_invocations,
            verifier_deltas_by_case=verifier_deltas_by_case,
        )
        observations = await check_candidate_behavior(
            source_eval_ref=paired_source_eval_ref,
            candidate_eval_ref=candidate_eval_ref,
            capabilities=capabilities,
            model_config_ref=self.config.evaluation_result_analyzer.model_config_ref,
            output_dir=output_dir / "behavior_check",
            output_repair=self.config.evaluation_result_analyzer.output_repair,
        ) if not _eval_has_errors(candidate_eval_ref) else {}
        for case_id, observation in observations.items():
            required_names = []
            for item in capabilities:
                if case_id not in item.get("target_case_ids", []):
                    continue
                if item.get("action_group") in {"tool", "skill"}:
                    required_names.append(item)
            observation["availability"] = (
                "yes" if required_names and all(
                    item.get("runtime_name") in (invoked_tools_by_case if item["action_group"] == "tool"
                                                 else invoked_skills_by_case).get(case_id, set())
                    for item in required_names) else "unknown"
            )
            observation["next_action"] = feedback_route(
                observation, task_passed=case_id in _passing_case_ids(candidate_eval_ref),
                score_improved=target_improved if self.config.promotion.continuous else None,
            )
        if accepted and any(item["next_action"] != "verified" for item in observations.values()):
            accepted = False
            reason = "candidate_behavior_change_not_verified"
            failure_class = "behavior_evidence_inconclusive"
            target_confirmation["confirmed"] = False
        candidate_failure_analysis_ref = ""
        candidate_failure_analysis_status = "not_requested"
        candidate_failure_analysis_error: dict[str, Any] = {}
        candidate_failure_diagnoses: dict[str, list[dict[str, Any]]] = {}
        candidate_behavior_by_case = {
            case_id: {
                "gate_reason": reason,
                "failure_class": failure_class,
                "behavior_check": observations.get(case_id, {}),
                "capabilities": [
                    {key: capability.get(key) for key in ("action_group", "runtime_name", "target_path")}
                    for capability in capabilities
                    if case_id in (capability.get("target_case_ids") or target_case_ids)
                ],
                "invoked_skill_names": sorted(invoked_skills_by_case.get(case_id, set())),
                "invoked_tool_names": sorted(invoked_tools_by_case.get(case_id, set())),
                "missing_skill_invocations": [
                    dict(item) for item in missing_skill_invocations if item.get("target_case_id") == case_id
                ],
                "missing_tool_invocations": [
                    dict(item) for item in missing_tool_invocations if item.get("target_case_id") == case_id
                ],
            }
            for case_id in target_case_ids
        }
        can_pair = not accepted and not _eval_has_errors(candidate_eval_ref)
        definite = "inconclusive" not in reason and failure_class != "behavior_evidence_inconclusive"
        operational = _is_operational_repair({"candidate_behavior_by_case": candidate_behavior_by_case})
        if can_pair and definite and not operational:
            paired_feedback = {
                "by_case": {
                    case_id: [
                        {
                            "kind": "paired_source_candidate_delta",
                            "verifier_delta": dict(delta),
                            "candidate_patch_excerpt": str(candidate_patch_excerpts_by_case.get(case_id, "")),
                            "candidate_behavior": candidate_behavior_by_case.get(case_id, {}),
                            "source_eval_ref_path": paired_source_eval_ref,
                            "candidate_eval_ref_path": candidate_eval_ref,
                        }
                    ]
                    for case_id, delta in verifier_deltas_by_case.items()
                }
            }
            try:
                candidate_failure_analysis_ref = await self._analyze(
                    eval_ref_path=candidate_eval_ref,
                    harness_refs_path=candidate_harness_refs_path,
                    output_dir=output_dir / "failure_analysis",
                    source_stage="single_harness_candidate_failure",
                    prior_candidate_feedback=paired_feedback,
                    node_ref=node_ref or "h0",
                    on_event=on_event,
                )
                candidate_failure_diagnoses = _compact_analysis_diagnoses(candidate_failure_analysis_ref)
                candidate_failure_analysis_status = "completed"
            except AnalysisUnavailableError as exc:
                candidate_failure_analysis_ref = exc.analysis_ref_path
                candidate_failure_analysis_status = "unavailable"
                candidate_failure_analysis_error = exc.details()
        return {
            "accepted": accepted,
            "status": (
                "accepted"
                if accepted
                else "inconclusive"
                if "inconclusive" in reason or "error_cases" in reason
                else "rejected"
            ),
            "reason": reason,
            "failure_class": failure_class,
            **base,
            "candidate_eval_ref_path": candidate_eval_ref,
            "candidate_score": candidate_score,
            "score_delta": score_delta,
            "target_case_ids": sorted(target_case_ids),
            "source_target_score": source_target_score,
            "candidate_target_score": candidate_target_score,
            "target_score_delta": target_score_delta,
            "source_native_target_score": source_native_target_score,
            "candidate_native_target_score": candidate_native_target_score,
            "native_target_score_delta": candidate_native_target_score - source_native_target_score,
            "native_dimension_deltas_by_case": native_dimension_deltas_by_case,
            "native_dimension_delta": native_dimension_delta,
            "native_signal_role": "continuous_case_score" if self.config.promotion.continuous else "diagnostic_only",
            "failing_target_case_ids": failing_target_case_ids,
            "improved_target_case_ids": improved_target_case_ids,
            "unimproved_target_case_ids": unimproved_target_case_ids,
            "regressed_target_case_ids": regressed_target_case_ids,
            "partial_progress_target_case_ids": partial_progress_target_case_ids,
            "verifier_progress_target_case_ids": verifier_progress_target_case_ids,
            "verifier_deltas_by_case": verifier_deltas_by_case,
            "candidate_patch_excerpts_by_case": candidate_patch_excerpts_by_case,
            "candidate_failure_analysis_ref_path": (candidate_failure_analysis_ref),
            "candidate_failure_analysis_status": candidate_failure_analysis_status,
            "candidate_failure_analysis_error": candidate_failure_analysis_error,
            "candidate_failure_diagnoses": candidate_failure_diagnoses,
            "candidate_behavior_by_case": candidate_behavior_by_case,
            "task_acceptance_contracts": task_acceptance_contracts,
            "non_target_case_ids": sorted(non_target_case_ids),
            "source_non_target_score": source_non_target_score,
            "candidate_non_target_score": candidate_non_target_score,
            "non_target_score_delta": non_target_score_delta,
            "regressed_non_target_case_ids": regressed_non_target_case_ids,
            "non_target_confirmation": non_target_confirmation,
            "expected_tool_names": expected_tools,
            "invoked_tool_names": invoked_tools,
            "invoked_tool_names_by_case": {case_id: sorted(names) for case_id, names in invoked_tools_by_case.items()},
            "pre_edit_invoked_tool_names_by_case": {
                case_id: sorted(names) for case_id, names in pre_edit_tools_by_case.items()
            },
            "missing_expected_tool_names": missing_tools,
            "missing_expected_tool_invocations": missing_tool_invocations,
            "inconclusive_capability_case_ids": sorted(inconclusive_capability_case_ids),
            "unverified_capability_invocations": unverified_capability_invocations,
            "expected_skill_names": expected_skills,
            "invoked_skill_names": invoked_skills,
            "invoked_skill_names_by_case": {
                case_id: sorted(names) for case_id, names in invoked_skills_by_case.items()
            },
            "pre_edit_invoked_skill_names_by_case": {
                case_id: sorted(names) for case_id, names in pre_edit_skills_by_case.items()
            },
            "first_persistent_edit_step_by_case": first_edit_steps_by_case,
            "pre_final_edit_invoked_names_by_case": {
                group: {case_id: sorted(names) for case_id, names in by_case.items()}
                for group, by_case in later_edit_usage.items()
            },
            "missing_expected_skill_names": missing_skills,
            "missing_expected_skill_invocations": missing_skill_invocations,
            "candidate_evaluation_mode": "natural",
            "failed_machine_evidence": failed_machine_evidence,
            "target_confirmation": target_confirmation,
            "retention": retention,
        }


    candidate_gate = _candidate_gate


def _dataset_artifact(request: IterativeSingleHarnessRequest) -> DatasetArtifact:
    files = [str(Path(path).expanduser().resolve()) for path in request.dataset_files]
    dirs = {str(Path(path).parent) for path in files}
    if len(dirs) != 1:
        raise ValueError("single-harness dataset files must share one directory")
    return DatasetArtifact(
        dataset_id=request.dataset_id,
        dataset_dir=next(iter(dirs)),
        dataset_files=files,
        cases=len(load_cases(files)),
    )


def load_cases(dataset_files: list[str]) -> list[dict[str, Any]]:
    """Load and validate the dataset cases accepted by this engine."""

    cases: list[dict[str, Any]] = []
    for dataset_file in dataset_files:
        path = Path(dataset_file).expanduser().resolve()
        for index, case in enumerate(load_json_cases(path), start=1):
            cases.append({**case, "case_path": str(path), "case_index": index})
    case_ids = [str(case.get("case_id", "") or "").strip() for case in cases]
    if any(not case_id for case_id in case_ids):
        raise ValueError("single-harness dataset cases must have non-empty case_id values")
    seen_case_ids: set[str] = set()
    duplicates: set[str] = set()
    for case_id in case_ids:
        if case_id in seen_case_ids:
            duplicates.add(case_id)
        seen_case_ids.add(case_id)
    if duplicates:
        raise ValueError(f"single-harness dataset contains duplicate case ids: {sorted(duplicates)}")
    return cases


def _load_cases(dataset_files: list[str]) -> list[dict[str, Any]]:
    """Compatibility alias for integrations that used the private helper."""

    return load_cases(dataset_files)


def _validate_and_filter_planned_batches(
    batches: list[list[dict[str, Any]]],
    *,
    expected_case_ids: set[str],
) -> list[list[dict[str, Any]]]:
    """Reject missing/duplicate requested cases and ignore neighboring datasets."""
    filtered: list[list[dict[str, Any]]] = []
    seen: set[str] = set()
    for batch in batches:
        selected: list[dict[str, Any]] = []
        for case in batch:
            case_id = str(case.get("case_id", "") or "").strip()
            if case_id not in expected_case_ids:
                continue
            if case_id in seen:
                raise ValueError(f"data loader returned duplicate requested case id: {case_id}")
            seen.add(case_id)
            selected.append(case)
        if selected:
            filtered.append(selected)
    missing = sorted(expected_case_ids - seen)
    if missing:
        raise ValueError(f"data loader omitted requested case ids: {missing}")
    return filtered


def _validate_single_harness_refs(harness_refs_path: str) -> None:
    path = Path(harness_refs_path).expanduser().resolve()
    with path.open("r", encoding="utf-8") as file:
        data = yaml.safe_load(file) or {}
    if not isinstance(data, dict):
        raise ValueError(f"harness refs must be a mapping: {path}")
    refs = data.get("harness_refs")
    if isinstance(refs, dict):
        normalized = {str(role): str(ref) for role, ref in refs.items() if str(ref).strip()}
    else:
        normalized = {
            str(role): str(ref)
            for role, ref in data.items()
            if isinstance(ref, str) and role not in {"version", "source_harness_refs_path"}
        }
    if len(normalized) != 1:
        raise ValueError(
            f"single harness optimization requires exactly one harness ref; got {len(normalized)} "
            f"from {harness_refs_path}"
        )


def _request_fingerprint(
    request: IterativeSingleHarnessRequest,
    source_harness_refs_path: str,
    *,
    sibling_candidate_count: int,
    improver_policy_digest: str,
) -> dict[str, Any]:
    return {
        "optimization_chain_version": 20,
        "dataset_files": [str(Path(path).expanduser().resolve()) for path in request.dataset_files],
        "dataset_sha256": [_file_sha256(path) for path in request.dataset_files],
        "source_harness_refs_path": source_harness_refs_path,
        "baseline_eval_ref_path": (
            str(Path(request.baseline_eval_ref_path).expanduser().resolve()) if request.baseline_eval_ref_path else ""
        ),
        "baseline_eval_ref_sha256": (
            _file_sha256(request.baseline_eval_ref_path) if request.baseline_eval_ref_path else ""
        ),
        "auto_full_baseline": bool(request.auto_full_baseline),
        "sibling_candidate_count": sibling_candidate_count,
        "improver_policy_digest": improver_policy_digest,
    }


def _file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).expanduser().resolve().open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_candidate_error(exc: Exception) -> dict[str, str]:
    message = str(exc).strip()
    message = re.sub(r"(?i)\bsk-[A-Za-z0-9._-]{8,}", "[redacted]", message)
    message = re.sub(r"(?i)(api[_-]?key\s*[=:]\s*)\S+", r"\1[redacted]", message)
    message = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)\S+", r"\1[redacted]", message)
    return {
        "error_type": type(exc).__name__,
        "message": message[:2_000],
    }


def _result_from_state(
    state: dict[str, Any],
    state_path: Path,
    report_path: Path,
) -> IterativeSingleHarnessResult:
    return IterativeSingleHarnessResult(
        state_path=str(state_path),
        report_path=str(report_path),
        current_harness_refs_path=str(state["current_harness_refs_path"]),
        best_harness_refs_path=str(state["best_harness_refs_path"]),
        published_harness_refs_path=str(state.get("published_harness_refs_path", "")),
        best_score=_number(state.get("best_score")),
    )


def _prior_eval_refs_from_state(state: dict[str, Any]) -> list[str]:
    refs = [str(state.get("baseline_eval_ref_path") or "")]
    refs.extend(
        str(item.get("eval_ref_path") or "")
        for item in state.get("epoch_checkpoints", [])
        if isinstance(item, dict)
    )
    return [ref for ref in refs if ref]


def _load_or_create_state(
    *,
    state_path: Path,
    resume: bool,
    fingerprint: dict[str, Any],
    source_harness_refs_path: str,
    dataset: DatasetArtifact,
    allowed_action_groups: list[str] | None = None,
) -> dict[str, Any]:
    if resume and state_path.is_file():
        state = _read_yaml(state_path)
        stored_fingerprint = state.get("fingerprint")
        if not _resume_fingerprint_matches(stored_fingerprint, fingerprint):
            raise ValueError("resume inputs do not match single-harness state")
        if stored_fingerprint != fingerprint:
            state["fingerprint"] = fingerprint
        state.setdefault(
            "working_harness_refs_path",
            state.get("current_harness_refs_path", source_harness_refs_path),
        )
        state.setdefault("retained_case_ids", [])
        state.setdefault("best_eval_ref_path", "")
        state.setdefault("baseline_eval_ref_path", "")
        state.setdefault("baseline_score", None)
        state.setdefault("publication_status", "not_published")
        state.setdefault("optimization_journal", [])
        state.setdefault("lever_scoreboard", {})
        state.setdefault("improvement_instances", {})
        state.setdefault("candidate_feedback_ledger_path", "")
        return state
    return {
        "version": 7,
        "status": "running",
        "mode": "single_harness_benchmark",
        "fingerprint": fingerprint,
        "dataset": asdict(dataset),
        "allowed_action_groups": list(
            _ALLOWED_ACTION_GROUPS if allowed_action_groups is None else allowed_action_groups
        ),
        "allowed_prompt_surfaces": list(_ALLOWED_PROMPT_SURFACES),
        "source_harness_refs_path": source_harness_refs_path,
        "current_harness_refs_path": source_harness_refs_path,
        "working_harness_refs_path": source_harness_refs_path,
        "best_harness_refs_path": source_harness_refs_path,
        "published_harness_refs_path": "",
        "publication_status": "not_published",
        "best_score": None,
        "best_eval_ref_path": "",
        "baseline_eval_ref_path": "",
        "baseline_score": None,
        "retained_case_ids": [],
        "batch_plan_paths": {},
        "completed_batches": {},
        "candidate_gates": [],
        "improvement_instances": {},
        "epoch_checkpoints": [],
        "optimization_journal": [],
        "lever_scoreboard": {},
        "candidate_feedback_ledger_path": "",
    }


def _initialize_frozen_baseline(
    state: dict[str, Any],
    *,
    baseline_eval_ref_path: str,
    source_harness_refs_path: str,
    expected_case_ids: set[str],
) -> None:
    """Seed global comparison state without changing per-batch execution."""
    if not baseline_eval_ref_path:
        return

    baseline_path = Path(baseline_eval_ref_path).expanduser().resolve()
    if not _eval_ref_complete(baseline_path):
        raise ValueError(f"baseline eval ref is incomplete: {baseline_path}")
    baseline = _read_yaml(baseline_path)

    raw_refs_path = str(baseline.get("harness_refs_path", "") or "").strip()
    if not raw_refs_path:
        raise ValueError(f"baseline eval ref has no harness_refs_path: {baseline_path}")
    recorded_refs_path = Path(raw_refs_path).expanduser()
    if not recorded_refs_path.is_absolute():
        recorded_refs_path = baseline_path.parent / recorded_refs_path
    if recorded_refs_path.resolve() != Path(source_harness_refs_path).expanduser().resolve():
        raise ValueError("baseline eval ref was not produced by the source Harness")

    raw_cases = baseline.get("cases")
    if not isinstance(raw_cases, list):
        raise ValueError(f"baseline eval ref has no cases: {baseline_path}")
    baseline_case_ids = [str(case.get("case_id", "") or "") for case in raw_cases if isinstance(case, dict)]
    if any(not case_id for case_id in baseline_case_ids) or len(baseline_case_ids) != len(set(baseline_case_ids)):
        raise ValueError(f"baseline eval ref contains missing or duplicate case ids: {baseline_path}")
    if set(baseline_case_ids) != expected_case_ids:
        missing = sorted(expected_case_ids - set(baseline_case_ids))
        extra = sorted(set(baseline_case_ids) - expected_case_ids)
        raise ValueError(f"baseline eval ref does not match the frozen dataset: missing={missing}, extra={extra}")

    existing_baseline = str(state.get("baseline_eval_ref_path", "") or "")
    if existing_baseline and Path(existing_baseline).expanduser().resolve() != baseline_path:
        raise ValueError("resume baseline eval ref does not match single-harness state")
    state["baseline_eval_ref_path"] = str(baseline_path)
    state["baseline_score"] = _eval_score(baseline_path)
    if not str(state.get("best_eval_ref_path", "") or ""):
        state["best_eval_ref_path"] = str(baseline_path)
        state["best_score"] = state["baseline_score"]
        state["retained_case_ids"] = sorted(_passing_case_ids(baseline_path))


def _resume_fingerprint_matches(stored: Any, requested: dict[str, Any]) -> bool:
    if stored == requested:
        return True
    if not isinstance(stored, dict):
        return False
    if stored.get("optimization_chain_version") != 12:
        return False
    if requested.get("optimization_chain_version") != 13:
        return False
    if requested.get("improver_policy_digest") != default_improver_policy().canonical_digest:
        return False
    migrated = dict(stored)
    migrated["optimization_chain_version"] = 13
    migrated["improver_policy_digest"] = requested["improver_policy_digest"]
    return migrated == requested


def _refresh_optimization_experience(
    state: dict[str, Any],
    output_dir: Path,
) -> None:
    """Rebuild the cross-round journal and lever scoreboard from gated experiments."""
    journal: list[dict[str, Any]] = []
    for gate in state.get("candidate_gates", []):
        if not isinstance(gate, dict):
            continue
        if (
            str(gate.get("status", "")) == "inconclusive"
            or str(gate.get("failure_class", "")) == "infrastructure_or_evidence_failure"
        ):
            continue
        capabilities = [capability for capability in gate.get("capabilities", []) if isinstance(capability, dict)] or [
            {}
        ]
        for capability in capabilities:
            decision = (
                dict(capability.get("lever_decision", {})) if isinstance(capability.get("lever_decision"), dict) else {}
            )
            epoch_checkpoint = gate.get("epoch_checkpoint_outcome", {})
            if not isinstance(epoch_checkpoint, dict):
                epoch_checkpoint = {}
            journal.append(
                {
                    "experiment_id": (
                        f"e{int(gate.get('epoch', 0) or 0):03d}-"
                        f"b{int(gate.get('batch_index', 0) or 0):03d}-"
                        f"{capability.get('action_id', 'no_action')}"
                    ),
                    "epoch": int(gate.get("epoch", 0) or 0),
                    "batch_index": int(gate.get("batch_index", 0) or 0),
                    "action_id": str(capability.get("action_id", "") or ""),
                    "surface": str(capability.get("action_group", "") or ""),
                    "lever": str(decision.get("selected_lever", "unresolved") or "unresolved"),
                    "lever_decision": decision,
                    "target_case_ids": list(gate.get("target_case_ids", [])),
                    "source_target_score": _number(gate.get("source_target_score")),
                    "candidate_target_score": _number(gate.get("candidate_target_score")),
                    "target_score_delta": _number(gate.get("target_score_delta")),
                    "non_target_score_delta": _number(gate.get("non_target_score_delta")),
                    "status": str(gate.get("status", "") or ""),
                    "reason": str(gate.get("reason", "") or ""),
                    "failure_class": str(gate.get("failure_class", "") or ""),
                    "outcome": _experiment_outcome(gate),
                    "source_eval_ref_path": str(gate.get("paired_source_eval_ref_path", "") or ""),
                    "candidate_eval_ref_path": str(gate.get("candidate_eval_ref_path", "") or ""),
                    "candidate_failure_analysis_ref_path": str(
                        gate.get("candidate_failure_analysis_ref_path", "") or ""
                    ),
                    "verifier_deltas_by_case": dict(
                        gate.get("verifier_deltas_by_case", {})
                        if isinstance(gate.get("verifier_deltas_by_case"), dict)
                        else {}
                    ),
                    "candidate_patch_excerpts_by_case": dict(
                        gate.get("candidate_patch_excerpts_by_case", {})
                        if isinstance(gate.get("candidate_patch_excerpts_by_case"), dict)
                        else {}
                    ),
                    "candidate_failure_diagnoses": dict(
                        gate.get("candidate_failure_diagnoses", {})
                        if isinstance(gate.get("candidate_failure_diagnoses"), dict)
                        else {}
                    ),
                    "candidate_behavior_by_case": dict(gate.get("candidate_behavior_by_case", {})),
                    "epoch_checkpoint": {
                        "status": str(epoch_checkpoint.get("status", "") or ""),
                        "eval_ref_path": str(epoch_checkpoint.get("eval_ref_path", "") or ""),
                        "failed_target_case_ids": list(epoch_checkpoint.get("failed_target_case_ids", []) or []),
                    },
                }
            )

    scoreboard: dict[str, dict[str, Any]] = {}
    for record in journal:
        lever = str(record.get("lever", "unresolved") or "unresolved")
        entry = scoreboard.setdefault(
            lever,
            {
                "attempts": 0,
                "accepted": 0,
                "rejected": 0,
                "target_improvements": 0,
                "partial_contract_progress": 0,
                "regressions": 0,
                "total_target_score_delta": 0.0,
                "surfaces": {},
                "last_reason": "",
            },
        )
        entry["attempts"] += 1
        accepted = record.get("status") == "accepted"
        entry["accepted" if accepted else "rejected"] += 1
        target_delta = _number(record.get("target_score_delta")) or 0.0
        entry["total_target_score_delta"] += target_delta
        if target_delta > 0:
            entry["target_improvements"] += 1
        if record.get("outcome") == "partial_contract_progress":
            entry["partial_contract_progress"] += 1
        if record.get("outcome") == "regressed":
            entry["regressions"] += 1
        surface = str(record.get("surface", "") or "unknown")
        entry["surfaces"][surface] = entry["surfaces"].get(surface, 0) + 1
        entry["last_reason"] = str(record.get("reason", "") or "")
    for entry in scoreboard.values():
        attempts = int(entry["attempts"] or 0)
        entry["average_target_score_delta"] = entry.pop("total_target_score_delta") / attempts if attempts else 0.0

    state["optimization_journal"] = journal
    state["lever_scoreboard"] = scoreboard
    journal_path = output_dir / "optimization_journal.yaml"
    scoreboard_path = output_dir / "lever_scoreboard.yaml"
    _write_yaml_atomic(journal_path, {"version": 1, "experiments": journal})
    _write_yaml_atomic(scoreboard_path, {"version": 1, "levers": scoreboard})
    state["optimization_journal_path"] = str(journal_path)
    state["lever_scoreboard_path"] = str(scoreboard_path)


def _experiment_outcome(gate: dict[str, Any]) -> str:
    if gate.get("regressed_target_case_ids") or gate.get("regressed_non_target_case_ids"):
        return "regressed"
    if (_number(gate.get("target_score_delta")) or 0.0) > 0:
        return "flipped" if gate.get("status") == "accepted" else "improved_but_rejected"
    verifier_deltas = gate.get("verifier_deltas_by_case", {})
    if isinstance(verifier_deltas, dict) and any(
        isinstance(delta, dict) and delta.get("newly_passed_fail_to_pass") for delta in verifier_deltas.values()
    ):
        return "partial_contract_progress"
    return "still_failed"


def _candidate_capabilities(member_info: dict[str, Any]) -> list[dict[str, Any]]:
    plan = _read_yaml(str(member_info.get("plan_path", "") or ""))
    issue_case_ids, target_case_ids_by_role = _target_case_ids(plan, member_info)
    capabilities: list[dict[str, Any]] = []
    for action in plan.get("actions", []) if isinstance(plan, dict) else []:
        if not isinstance(action, dict):
            continue
        target_path = str(action.get("target_path", "") or "")
        constraints = action.get("constraints") if isinstance(action.get("constraints"), dict) else {}
        optimization_contracts = [
            dict(item) for item in constraints.get("optimization_contracts", []) if isinstance(item, dict)
        ]
        phases = {
            str(item["decision_contract"].get("activation_phase", ""))
            if isinstance(item.get("decision_contract"), dict)
            else ""
            for item in optimization_contracts
        }
        decision_contracts = [
            dict(item.get("decision_contract", {}))
            for item in optimization_contracts
            if isinstance(item.get("decision_contract"), dict)
        ]
        capabilities.append(
            {
                "action_id": str(action.get("action_id", "") or ""),
                "role": str(action.get("role", "") or ""),
                "action_group": str(action.get("action_group", "") or ""),
                "operation": str(action.get("operation", "") or ""),
                "description": str(action.get("description", "") or ""),
                "rationale": str(action.get("rationale", "") or ""),
                "intervention": str(action.get("intervention", "") or ""),
                "target_path": target_path,
                "runtime_name": _capability_runtime_name(
                    str(action.get("action_group", "") or ""),
                    target_path,
                ),
                "expected_effect": str(action.get("expected_effect", "") or ""),
                "activation_phase": next(iter(phases)) if len(phases) == 1 else "",
                "decision_contracts": decision_contracts,
                "attributed_issue_ids": [str(item) for item in action.get("attributed_issue_ids", []) if str(item)],
                "analyzer_counterfactual_predictions": [
                    str(item) for item in constraints.get("analyzer_counterfactual_predictions", []) if str(item)
                ],
                "lever_decision": (
                    dict(constraints.get("lever_decision", {}))
                    if isinstance(constraints.get("lever_decision"), dict)
                    else {}
                ),
                "optimization_hypothesis_ids": [
                    str(item.get("hypothesis_id", "") or "")
                    for item in optimization_contracts
                    if str(item.get("hypothesis_id", "") or "")
                ],
                "source_causal_hypothesis_id": str(constraints.get("source_causal_hypothesis_id", "") or ""),
                "source_causal_hypothesis_ids": [
                    str(item) for item in constraints.get("source_causal_hypothesis_ids", []) if str(item)
                ],
                "source_causal_hypothesis_semantic_id": str(
                    constraints.get("source_causal_hypothesis_semantic_id", "") or ""
                ),
                "source_causal_hypothesis_semantic_ids": [
                    str(item) for item in constraints.get("source_causal_hypothesis_semantic_ids", []) if str(item)
                ],
                "optimization_contract_sha256": [
                    str(item.get("content_sha256", "") or "")
                    for item in optimization_contracts
                    if str(item.get("content_sha256", "") or "")
                ],
                "target_case_ids": sorted(
                    _action_target_case_ids(
                        action,
                        issue_case_ids=issue_case_ids,
                        target_case_ids_by_role=target_case_ids_by_role,
                    )
                ),
            }
        )
    return capabilities


def _member_composition_mode(member_info: dict[str, Any]) -> str:
    """Return the candidate package-composition contract, when declared."""
    metadata = member_info.get("metadata", {})
    metadata = metadata if isinstance(metadata, dict) else {}
    return str(member_info.get("composition_mode", metadata.get("composition_mode", "")) or "")


def _target_case_ids(
    plan: dict[str, Any],
    member_info: dict[str, Any],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    metadata = member_info.get("metadata") if isinstance(member_info.get("metadata"), dict) else {}
    issue_case_ids = _analysis_issue_case_ids(str(metadata.get("analysis_result_path", "") or ""))

    result: dict[str, set[str]] = {}
    for target in plan.get("targets", []) if isinstance(plan, dict) else []:
        if not isinstance(target, dict):
            continue
        role = str(target.get("role", target.get("member_name", "")) or "")
        if not role:
            continue
        role_case_ids = result.setdefault(role, set())
        for issue_id in target.get("attributed_issue_ids", []):
            role_case_ids.update(issue_case_ids.get(str(issue_id), set()))
        for evidence in target.get("evidence_refs", []):
            if not isinstance(evidence, dict):
                continue
            case_id = str(evidence.get("case_id", "") or "")
            if case_id:
                role_case_ids.add(case_id)
            issue_id = str(evidence.get("issue_id", "") or "")
            if issue_id:
                role_case_ids.update(issue_case_ids.get(issue_id, set()))
    return issue_case_ids, result


def _analysis_issue_case_ids(analysis_ref: str | Path) -> dict[str, set[str]]:
    analysis = _read_yaml(analysis_ref)
    issue_case_ids: dict[str, set[str]] = {}
    for issue in analysis.get("issues", []) if isinstance(analysis, dict) else []:
        if not isinstance(issue, dict):
            continue
        issue_id = str(issue.get("issue_id", "") or "")
        if not issue_id:
            continue
        case_ids = {str(case_id) for case_id in issue.get("affected_cases", []) if str(case_id)}
        for evidence in issue.get("evidence", []):
            if isinstance(evidence, dict) and str(evidence.get("case_id", "") or ""):
                case_ids.add(str(evidence["case_id"]))
        issue_case_ids[issue_id] = case_ids
    return issue_case_ids


def _must_preserve_budget_for_siblings(
    *,
    remaining_attempt_budget: int | None,
    remaining_sibling_count: int,
) -> bool:
    """Keep queued alternatives reachable before deepening one failed route."""
    return (
        remaining_attempt_budget is not None
        and remaining_sibling_count > 0
        and remaining_attempt_budget <= remaining_sibling_count
    )


def _analysis_issue_signatures(analysis_ref: str | Path) -> dict[str, str]:
    """Build stable semantic keys so a residual loop cannot retry one issue."""
    analysis = _read_yaml(analysis_ref)
    signatures: dict[str, str] = {}
    for issue in analysis.get("issues", []) if isinstance(analysis, dict) else []:
        if not isinstance(issue, dict):
            continue
        issue_id = str(issue.get("issue_id", "") or "")
        if not issue_id:
            continue
        metadata = issue.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        attribution = metadata.get("attribution", {})
        attribution = attribution if isinstance(attribution, dict) else {}
        semantic_payload = {
            "category": str(issue.get("category", "") or "").strip().lower(),
            "summary": " ".join(str(issue.get("summary", "") or "").lower().split()),
            "recommendation": " ".join(str(issue.get("recommendation", "") or "").lower().split()),
            "failure_mode": " ".join(str(issue.get("failure_mode", "") or "").lower().split()),
            "target_ref": str(attribution.get("target_ref", issue.get("target_ref", "")) or "").strip().lower(),
            "affected_cases": sorted(str(case_id) for case_id in issue.get("affected_cases", []) if str(case_id)),
        }
        if not any(value for key, value in semantic_payload.items() if key != "affected_cases"):
            signatures[issue_id] = issue_id
            continue
        encoded = json.dumps(
            semantic_payload,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        signatures[issue_id] = hashlib.sha256(encoded).hexdigest()
    return signatures


def _cases_with_ids(cases: list[dict[str, Any]], case_ids: set[str]) -> list[dict[str, Any]]:
    """Keep source order while selecting active cases by identifier."""
    return [case for case in cases if str(case.get("case_id", "") or "") in case_ids]


def _sync_retained_case_ids(
    retained_case_ids: set[str],
    evaluated_case_scores: dict[str, float],
    *,
    passing_case_ids: set[str] | None = None,
) -> None:
    """Replace retention state for every case observed in a fresh evaluation."""
    retained_case_ids.difference_update(evaluated_case_scores)
    if passing_case_ids is None:
        passing_case_ids = {case_id for case_id, score in evaluated_case_scores.items() if score >= 1.0}
    retained_case_ids.update(passing_case_ids & evaluated_case_scores.keys())


def _rejected_capability_history(candidate_gates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rejected: list[dict[str, Any]] = []
    copied_fields = (
        "target_confirmation",
        "epoch_checkpoint_outcome",
        "verifier_deltas_by_case",
        "candidate_failure_diagnoses",
        "candidate_behavior_by_case",
    )
    for gate in candidate_gates:
        if gate.get("status") != "rejected":
            continue
        for capability in gate.get("capabilities", []):
            if not isinstance(capability, dict):
                continue
            item = dict(capability)
            item["rejection_reason"] = str(gate.get("reason", ""))
            item["failure_class"] = str(gate.get("failure_class", ""))
            for field in copied_fields:
                value = gate.get(field, {})
                item[field] = dict(value) if isinstance(value, dict) else {}
            rejected.append(item)
    return rejected


def _capability_action_ids(gates: list[dict[str, Any]]) -> list[str]:
    action_ids: set[str] = set()
    for gate in gates:
        for capability in gate.get("capabilities", []):
            action_id = str(capability.get("action_id", "") or "")
            if action_id:
                action_ids.add(action_id)
    return sorted(action_ids)


def _expected_runtime_names(
    capabilities: list[dict[str, Any]],
    *,
    action_group: str,
) -> list[str]:
    names: set[str] = set()
    for capability in capabilities:
        if capability.get("action_group") != action_group:
            continue
        if capability.get("operation") not in {"add", "modify"}:
            continue
        runtime_name = str(capability.get("runtime_name", ""))
        if runtime_name:
            names.add(runtime_name)
    return sorted(names)


def _compact_analysis_diagnoses(
    analysis_ref: str | Path,
) -> dict[str, list[dict[str, Any]]]:
    """Load the candidate analyzer's causal result, not just its score."""
    analysis = _read_yaml(analysis_ref)
    metadata = analysis.get("metadata", {})
    metadata = metadata if isinstance(metadata, dict) else {}
    diagnoses_path = Path(str(metadata.get("per_case_diagnoses_path", "") or ""))
    if not diagnoses_path.is_file():
        return {}
    try:
        payload = json.loads(diagnoses_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    compact: dict[str, list[dict[str, Any]]] = {}
    for diagnosis in payload.get("per_case_diagnoses", []):
        if not isinstance(diagnosis, dict):
            continue
        case_id = str(diagnosis.get("case_id", "") or "")
        if not case_id:
            continue
        diagnosis_fields = (
            "summary",
            "root_cause",
            "critical_mistake",
            "general_mechanism",
            "recommendation",
            "decision_contract",
            "target_ref",
            "confidence",
            "diagnosis_status",
            "analysis_failed",
        )
        compact.setdefault(case_id, []).append(
            {key: diagnosis.get(key) for key in diagnosis_fields if key in diagnosis}
        )
    return compact


def _uniform_assessment_value(assessments: list[dict[str, Any]], key: str) -> str:
    values = {str(item.get(key, "") or "").strip().casefold() for item in assessments}
    values.discard("")
    return next(iter(values)) if len(values) == 1 else "mixed" if values else "unknown"


def _causal_candidate_failure_classification(activation_by_case: dict[str, dict[str, Any]]) -> str:
    """Route a rejected candidate by realized action, not score alone."""
    states = {
        str(item.get("state", "") or "").strip().casefold()
        for item in activation_by_case.values()
        if isinstance(item, dict)
    }
    behavioral = [
        item.get("behavior_activation", {})
        for item in activation_by_case.values()
        if isinstance(item, dict) and isinstance(item.get("behavior_activation"), dict)
    ]
    behavior_values = {
        str(item.get("predicted_behavior_occurred", "") or "").strip().casefold() for item in behavioral
    } - {""}
    outcome_values = {
        str(item.get("predicted_outcome_occurred", "") or "").strip().casefold() for item in behavioral
    } - {""}
    if "not_triggered" in states or "no" in behavior_values:
        return "intervention_not_activated"
    if behavior_values == {"yes"} and "no" in outcome_values:
        return "action_occurred_but_hypothesis_refuted"
    if "no" in outcome_values:
        return "outcome_not_improved"
    return ""


def _prior_candidate_feedback(
    state: dict[str, Any],
    cases: list[dict[str, Any]],
) -> dict[str, Any]:
    """Select recent paired candidate evidence for cases being re-diagnosed."""
    active_case_ids = {str(case.get("case_id", "") or "") for case in cases if str(case.get("case_id", "") or "")}
    by_case: dict[str, list[dict[str, Any]]] = {case_id: [] for case_id in active_case_ids}
    for record in state.get("optimization_journal", []):
        if not isinstance(record, dict):
            continue
        deltas = record.get("verifier_deltas_by_case", {})
        diagnoses = record.get("candidate_failure_diagnoses", {})
        patches = record.get("candidate_patch_excerpts_by_case", {})
        deltas = deltas if isinstance(deltas, dict) else {}
        diagnoses = diagnoses if isinstance(diagnoses, dict) else {}
        patches = patches if isinstance(patches, dict) else {}
        for case_id in active_case_ids & set(deltas):
            diagnosis_value = diagnoses.get(case_id, {})
            if isinstance(diagnosis_value, list):
                case_diagnoses = [dict(item) for item in diagnosis_value if isinstance(item, dict)]
            elif isinstance(diagnosis_value, dict):
                case_diagnoses = [dict(diagnosis_value)]
            else:
                case_diagnoses = []
            by_case[case_id].append(
                {
                    "experiment_id": str(record.get("experiment_id", "") or ""),
                    "surface": str(record.get("surface", "") or ""),
                    "outcome": str(record.get("outcome", "") or ""),
                    "failure_class": str(record.get("failure_class", "") or ""),
                    "verifier_delta": dict(deltas.get(case_id, {})),
                    "candidate_patch_excerpt": str(patches.get(case_id, "") or ""),
                    # Keep the singular field for older analyzer prompts while the
                    # plural field carries every independent diagnosis.
                    "candidate_failure_diagnosis": (dict(case_diagnoses[0]) if case_diagnoses else {}),
                    "candidate_failure_diagnoses": case_diagnoses,
                    "candidate_behavior": dict(record.get("candidate_behavior_by_case", {}).get(case_id, {})),
                }
            )
    return {"by_case": {case_id: records[-3:] for case_id, records in by_case.items() if records}}


def _action_target_case_ids(
    action: dict[str, Any],
    *,
    issue_case_ids: dict[str, set[str]],
    target_case_ids_by_role: dict[str, set[str]],
) -> set[str]:
    action_issue_ids = {str(issue_id) for issue_id in action.get("attributed_issue_ids", []) if str(issue_id)}
    if action_issue_ids:
        return {case_id for issue_id in action_issue_ids for case_id in issue_case_ids.get(issue_id, set())}
    return set(target_case_ids_by_role.get(str(action.get("role", "") or ""), set()))


def _bind_task_acceptance_contracts(
    cases: list[dict[str, Any]],
    *,
    analysis_ref: str,
    target_case_ids: set[str],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Attach current-case verifier feedback without freezing it into a Skill."""
    if not analysis_ref or not target_case_ids:
        return [dict(case) for case in cases], {}
    analysis = _read_yaml(analysis_ref)
    metadata = analysis.get("metadata") if isinstance(analysis, dict) else {}
    diagnoses_path = str(
        (metadata if isinstance(metadata, dict) else {}).get(
            "per_case_diagnoses_path",
            "",
        )
        or ""
    )
    if not diagnoses_path or not Path(diagnoses_path).is_file():
        return [dict(case) for case in cases], {}
    try:
        payload = json.loads(Path(diagnoses_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [dict(case) for case in cases], {}
    records = payload.get("per_case_diagnoses", []) if isinstance(payload, dict) else []
    diagnoses = {
        str(record.get("case_id", "") or ""): record
        for record in records
        if isinstance(record, dict) and str(record.get("case_id", "") or "")
    }
    contracts: dict[str, dict[str, Any]] = {}
    bound_cases: list[dict[str, Any]] = []
    for case in cases:
        cloned = dict(case)
        case_id = str(case.get("case_id", "") or "")
        diagnosis = diagnoses.get(case_id)
        if case_id in target_case_ids and diagnosis:
            verifier = diagnosis.get("verifier_observations")
            verifier = verifier if isinstance(verifier, dict) else {}
            contract = {
                "case_id": case_id,
                "failed_fail_to_pass_tests": list(verifier.get("failed_fail_to_pass_tests", []) or []),
                "failed_pass_to_pass_tests": list(verifier.get("failed_pass_to_pass_tests", []) or []),
                "verifier_failure_output_excerpt": str(diagnosis.get("verifier_failure_output_excerpt", "") or ""),
                "semantic_invariant": str(diagnosis.get("root_cause", "") or ""),
                "required_correction": str(diagnosis.get("recommendation", "") or ""),
                "local_official_contradiction": str(
                    (diagnosis.get("validation_observations") or {}).get(
                        "contradiction_explanation",
                        "",
                    )
                    if isinstance(diagnosis.get("validation_observations"), dict)
                    else ""
                ),
            }
            contracts[case_id] = contract
            _append_task_contract(cloned, contract)
        bound_cases.append(cloned)
    return bound_cases, contracts


def _append_task_contract(case: dict[str, Any], contract: dict[str, Any]) -> None:
    rendered = (
        "<task-acceptance-contract>\n"
        "This optimizer feedback is authoritative only for the current training case; "
        "do not copy it into a reusable Skill. The named FAIL_TO_PASS operation may not "
        "be replaced by a nearby convenience behavior. A locally available suite that "
        "does not contain the named test is regression evidence, not proof of this contract.\n"
        f"{json.dumps(contract, ensure_ascii=False, indent=2)}\n"
        "Before completion, run the exact named test when available. If it is unavailable, "
        "use the supplied authoritative failure output to enumerate competing semantics, "
        "including positive and negative/order/lifecycle boundaries when relevant. A "
        "self-authored probe may falsify a hypothesis only when its expected result is "
        "grounded in the task, verifier output, or repository history; it cannot certify "
        "equivalence to an unavailable official test. State unresolved verifier-only "
        "semantics explicitly instead of choosing the probe expectation yourself.\n"
        "</task-acceptance-contract>"
    )
    key = next(
        (name for name in ("input", "inputs", "task_input", "query", "prompt") if name in case),
        "input",
    )
    value = case.get(key, "")
    if key == "input" and isinstance(value, dict) and set(value) == {"user_message"}:
        copied = dict(value)
        copied["user_message"] = f"{copied.get('user_message', '')}\n\n{rendered}"
        case[key] = copied
        return
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2)
    case[key] = f"{value}\n\n{rendered}".strip()


def _persist_promotion(
    member_ref_path: str,
    candidate_refs_path: str,
    gate: dict[str, Any],
) -> None:
    status = str(gate.get("status", "") or "")
    accepted = bool(gate.get("accepted")) and status == "accepted"
    promotion_status = "promoted" if accepted else status
    candidate_manifest_paths: set[str] = set()
    for raw_path in (member_ref_path, candidate_refs_path):
        path = Path(raw_path).expanduser()
        if not path.is_file():
            continue
        payload = _read_yaml(path)
        metadata = payload.get("metadata")
        if isinstance(metadata, dict):
            manifest_path = str(metadata.get("candidate_manifest_path", "") or "")
            if manifest_path:
                candidate_manifest_paths.add(manifest_path)
        roles = payload.get("candidate_ready_roles", payload.get("published_roles", []))
        roles = [str(role) for role in roles] if isinstance(roles, list) else []
        payload["candidate_ready_roles"] = roles
        payload["promoted_roles"] = roles if accepted else []
        payload["promotion_status"] = promotion_status
        payload["candidate_gate"] = {
            "status": gate.get("status"),
            "reason": gate.get("reason"),
            "source_score": gate.get("source_score"),
            "candidate_score": gate.get("candidate_score"),
        }
        _write_yaml_atomic(path, payload)
    for raw_manifest_path in candidate_manifest_paths:
        manifest_path = Path(raw_manifest_path).expanduser()
        if not manifest_path.is_file():
            continue
        manifest = _read_yaml(manifest_path)
        manifest.update(
            {
                "status": "accepted" if accepted else status,
                "candidate_gate": {
                    "status": gate.get("status"),
                    "reason": gate.get("reason"),
                    "source_score": gate.get("source_score"),
                    "candidate_score": gate.get("candidate_score"),
                    "score_delta": gate.get("score_delta"),
                    "target_case_ids": gate.get("target_case_ids", []),
                    "target_confirmation": gate.get("target_confirmation", {}),
                    "epoch_checkpoint_outcome": gate.get(
                        "epoch_checkpoint_outcome",
                        {},
                    ),
                },
            }
        )
        _write_yaml_atomic(manifest_path, manifest)


def _update_batch_attempt_record(
    completed_batch: dict[str, Any],
    gate: dict[str, Any],
) -> None:
    """Keep per-issue attempt status aligned with the epoch checkpoint result."""
    member_ref = str(gate.get("member_optimization_ref_path", "") or "")
    for attempt in completed_batch.get("candidate_attempts", []):
        if not isinstance(attempt, dict):
            continue
        if str(attempt.get("member_optimization_ref_path", "") or "") != member_ref:
            continue
        attempt["candidate_gate_status"] = gate.get("status", "")
        attempt["candidate_gate_reason"] = gate.get("reason", "")
        return


def _eval_score(eval_ref_path: str | Path) -> float:
    payload = _read_yaml(eval_ref_path)
    scores = [_number(case.get("score")) for case in payload.get("cases", []) if isinstance(case, dict)]
    numeric = [score for score in scores if score is not None]
    return sum(numeric) / len(numeric) if numeric else 0.0


def _eval_case_scores(eval_ref_path: str | Path) -> dict[str, float]:
    payload = _read_yaml(eval_ref_path)
    scores: dict[str, float] = {}
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        score = _number(case.get("score"))
        if case_id and score is not None:
            scores[case_id] = score
    return scores


def _eval_case_native_signals(eval_ref_path: str | Path) -> dict[str, dict[str, Any]]:
    """Read the evaluator's generic search signals, falling back to strict score."""
    payload = _read_yaml(eval_ref_path)
    signals: dict[str, dict[str, Any]] = {}
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        fallback_score = _number(case.get("score"))
        if not case_id:
            continue
        result = _read_json(str(case.get("result_path", "") or ""))
        evaluation = result.get("evaluation", {})
        evaluation = evaluation if isinstance(evaluation, dict) else {}
        metadata = evaluation.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        contract = evaluation_optimization_signals(metadata)
        continuous = contract["continuous_score"]
        native_score = _number(continuous.get("value")) if continuous.get("availability") == "available" else None
        source = str(continuous.get("source") or "")
        dimensions: dict[str, float] = {}
        for name, dimension in contract["dimensions"].items():
            if not isinstance(dimension, dict) or dimension.get("availability") != "available":
                continue
            score = _number(dimension.get("value"))
            if score is not None:
                dimensions[str(name)] = score
        if native_score is None:
            native_score = fallback_score
            source = "eval_ref_score_fallback"
        if native_score is None:
            continue
        signals[case_id] = {
            "score": native_score,
            "source": source,
            "dimensions": dimensions,
        }
    return signals


def _native_case_scores(signals: dict[str, dict[str, Any]]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for case_id, signal in signals.items():
        score = _number(signal.get("score"))
        if score is not None:
            scores[case_id] = score
    return scores


def _paired_score_delta(
    source_scores: dict[str, float],
    candidate_scores: dict[str, float],
    case_id: str,
) -> float | None:
    source_score = _number(source_scores.get(case_id))
    candidate_score = _number(candidate_scores.get(case_id))
    if source_score is None or candidate_score is None:
        return None
    return candidate_score - source_score


def _native_dimension_deltas(
    source_signals: dict[str, dict[str, Any]],
    candidate_signals: dict[str, dict[str, Any]],
    target_case_ids: set[str],
) -> tuple[dict[str, dict[str, float]], float | None]:
    by_case: dict[str, dict[str, float]] = {}
    all_deltas: list[float] = []
    for case_id in sorted(target_case_ids):
        source_dimensions = source_signals.get(case_id, {}).get("dimensions", {})
        candidate_dimensions = candidate_signals.get(case_id, {}).get("dimensions", {})
        if not isinstance(source_dimensions, dict) or not isinstance(candidate_dimensions, dict):
            continue
        case_deltas: dict[str, float] = {}
        for name in sorted(set(source_dimensions) & set(candidate_dimensions)):
            source_score = _number(source_dimensions.get(name))
            candidate_score = _number(candidate_dimensions.get(name))
            if source_score is None or candidate_score is None:
                continue
            delta = candidate_score - source_score
            case_deltas[str(name)] = delta
            all_deltas.append(delta)
        if case_deltas:
            by_case[case_id] = case_deltas
    aggregate = sum(all_deltas) / len(all_deltas) if all_deltas else None
    return by_case, aggregate


def _eval_official_metrics(eval_ref_path: str | Path) -> dict[str, Any]:
    payload = _read_yaml(eval_ref_path)
    metrics = payload.get("official_metrics", {})
    return dict(metrics) if isinstance(metrics, dict) else {}


def _epoch_full_source_eval_ref(
    state: dict[str, Any],
    *,
    epoch: int,
    expected_case_ids: set[str],
) -> str:
    """Find an epoch source evaluation that covers the full frozen suite."""
    for key, record in state.get("completed_batches", {}).items():
        if not key.startswith(f"epoch_{epoch:03d}:") or not isinstance(record, dict):
            continue
        candidate = str(record.get("source_eval_ref_path", "") or "")
        if candidate and set(_eval_case_scores(candidate)) == expected_case_ids:
            return candidate
    return ""


def _eval_verifier_statuses(
    eval_ref_path: str | Path,
) -> dict[str, dict[str, Any]]:
    """Read dataset-neutral per-requirement outcomes without score collapse."""
    payload = _read_yaml(eval_ref_path)
    statuses: dict[str, dict[str, Any]] = {}
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        if not case_id:
            continue
        result = _read_json(str(case.get("result_path", "") or ""))
        evaluation = result.get("evaluation", {})
        evaluation = evaluation if isinstance(evaluation, dict) else {}
        metadata = evaluation.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        requirements = evaluation_requirement_results(metadata, case_id=case_id)
        instance_report = metadata.get("instance_report", {})
        instance_report = instance_report if isinstance(instance_report, dict) else {}
        report = instance_report.get(case_id, {})
        if not isinstance(report, dict) and len(instance_report) == 1:
            report = next(iter(instance_report.values()))
        report = report if isinstance(report, dict) else {}
        normalized: dict[str, Any] = {
            "patch_successfully_applied": report.get("patch_successfully_applied"),
            "resolved": report.get("resolved"),
            "empty_patch": metadata.get("empty_patch"),
            "requirement_results": requirements,
        }
        statuses[case_id] = normalized
    return statuses


def _verifier_deltas_by_case(
    source_eval_ref: str | Path,
    candidate_eval_ref: str | Path,
    target_case_ids: set[str],
) -> dict[str, dict[str, Any]]:
    """Compare paired official test operations for each target case."""
    source = _eval_verifier_statuses(source_eval_ref)
    candidate = _eval_verifier_statuses(candidate_eval_ref)
    deltas: dict[str, dict[str, Any]] = {}
    for case_id in sorted(target_case_ids):
        source_status = source.get(case_id, {})
        candidate_status = candidate.get(case_id, {})
        source_requirements = _requirement_result_index(source_status.get("requirement_results"))
        candidate_requirements = _requirement_result_index(candidate_status.get("requirement_results"))
        source_passed = {key for key, item in source_requirements.items() if item.get("passed") is True}
        candidate_passed = {key for key, item in candidate_requirements.items() if item.get("passed") is True}
        candidate_failed = {key for key, item in candidate_requirements.items() if item.get("passed") is False}
        newly_passed_keys = candidate_passed - source_passed
        regressed_keys = source_passed & candidate_failed

        source_f2p_success = _requirement_ids(source_passed, group=FAIL_TO_PASS_GROUP)
        candidate_f2p_success = _requirement_ids(candidate_passed, group=FAIL_TO_PASS_GROUP)
        candidate_f2p_failure = _requirement_ids(candidate_failed, group=FAIL_TO_PASS_GROUP)
        newly_passed = sorted(candidate_f2p_success - source_f2p_success)
        regressed_f2p = sorted(source_f2p_success - candidate_f2p_success)
        source_p2p_success = _requirement_ids(source_passed, group=PASS_TO_PASS_GROUP)
        candidate_p2p_failure = _requirement_ids(candidate_failed, group=PASS_TO_PASS_GROUP)
        regressed_p2p = sorted(source_p2p_success & candidate_p2p_failure)
        source_atomic_success = _requirement_ids(source_passed, group=ATOMIC_CHECK_GROUP)
        candidate_atomic_success = _requirement_ids(candidate_passed, group=ATOMIC_CHECK_GROUP)
        candidate_atomic_failure = _requirement_ids(candidate_failed, group=ATOMIC_CHECK_GROUP)
        newly_passed_atomic = sorted(candidate_atomic_success - source_atomic_success)
        regressed_atomic = sorted(source_atomic_success - candidate_atomic_success)
        newly_passed_requirements = _requirement_snapshots(candidate_requirements, newly_passed_keys)
        remaining_failed_requirements = _requirement_snapshots(candidate_requirements, candidate_failed)
        regressed_requirements = _requirement_snapshots(candidate_requirements, regressed_keys)
        improved_score_keys = set()
        regressed_score_keys = set()
        for key in source_requirements.keys() & candidate_requirements.keys():
            before = _number(source_requirements[key].get("score"))
            after = _number(candidate_requirements[key].get("score"))
            if before is None or after is None:
                continue
            if after < before:
                regressed_score_keys.add(key)
            elif after > before and str(candidate_requirements[key].get("evidence", "")).strip():
                improved_score_keys.add(key)
        improved_requirement_scores = _requirement_snapshots(candidate_requirements, improved_score_keys)
        regressed_requirement_scores = _requirement_snapshots(candidate_requirements, regressed_score_keys)
        deltas[case_id] = {
            "source_requirement_results": list(source_requirements.values()),
            "candidate_requirement_results": list(candidate_requirements.values()),
            "newly_passed_requirements": newly_passed_requirements,
            "remaining_failed_requirements": remaining_failed_requirements,
            "regressed_requirements": regressed_requirements,
            "improved_requirement_scores": improved_requirement_scores,
            "regressed_requirement_scores": regressed_requirement_scores,
            "source_fail_to_pass_success": sorted(source_f2p_success),
            "candidate_fail_to_pass_success": sorted(candidate_f2p_success),
            "newly_passed_fail_to_pass": newly_passed,
            "remaining_failed_fail_to_pass": sorted(candidate_f2p_failure),
            "regressed_fail_to_pass": regressed_f2p,
            "regressed_pass_to_pass": regressed_p2p,
            "source_passed_atomic_checks": sorted(source_atomic_success),
            "candidate_passed_atomic_checks": sorted(candidate_atomic_success),
            "newly_passed_atomic_checks": newly_passed_atomic,
            "remaining_failed_atomic_checks": sorted(candidate_atomic_failure),
            "regressed_atomic_checks": regressed_atomic,
            "partial_progress": bool(
                (newly_passed_requirements or improved_requirement_scores)
                and remaining_failed_requirements
                and not regressed_requirements
                and not regressed_requirement_scores
            ),
            "source_patch_successfully_applied": source_status.get("patch_successfully_applied"),
            "candidate_patch_successfully_applied": candidate_status.get("patch_successfully_applied"),
            "candidate_empty_patch": candidate_status.get("empty_patch"),
        }
    return deltas


def _requirement_result_index(value: Any) -> dict[tuple[str, str], dict[str, Any]]:
    if not isinstance(value, list):
        return {}
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in value:
        if not isinstance(raw, dict):
            continue
        requirement_id = str(raw.get("requirement_id", "") or "").strip()
        group = str(raw.get("group", "requirement") or "requirement").strip()
        if requirement_id:
            index[(group, requirement_id)] = dict(raw)
    return index


def _requirement_ids(keys: set[tuple[str, str]], *, group: str) -> set[str]:
    return {requirement_id for result_group, requirement_id in keys if result_group == group}


def _requirement_snapshots(
    index: dict[tuple[str, str], dict[str, Any]],
    keys: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    return [dict(index[key]) for key in sorted(keys) if key in index]


def _candidate_patch_excerpts_by_case(
    eval_ref_path: str | Path,
    target_case_ids: set[str],
) -> dict[str, str]:
    payload = _read_yaml(eval_ref_path)
    excerpts: dict[str, str] = {}
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        if case_id not in target_case_ids:
            continue
        result = _read_json(str(case.get("result_path", "") or ""))
        evaluation = result.get("evaluation", {})
        evaluation = evaluation if isinstance(evaluation, dict) else {}
        metadata = evaluation.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        patch_path = Path(str(metadata.get("model_patch_path", "") or ""))
        if not patch_path.is_file():
            excerpts[case_id] = ""
            continue
        try:
            patch = patch_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            patch = ""
        excerpts[case_id] = _bounded_candidate_text(patch)
    return excerpts


def _candidate_intervention_excerpts_by_case(
    capabilities: list[dict[str, Any]],
    target_case_ids: set[str],
) -> dict[str, str]:
    """Return the actual Harness mutations used in a paired evaluation.

    ``model_patch_path`` describes a task-agent workspace patch and is commonly
    absent for document or prompt-driven tasks.  Candidate feedback instead
    needs the Harness intervention that was under test.  Optimizers publish that
    immutable mutation on each capability before evaluation, so use it as the
    cross-domain source of truth.
    """
    excerpts: dict[str, list[str]] = {case_id: [] for case_id in target_case_ids}
    for capability in capabilities:
        if not isinstance(capability, dict):
            continue
        intervention = str(capability.get("intervention", "") or "").strip()
        if not intervention:
            continue
        capability_case_ids = {str(case_id) for case_id in capability.get("target_case_ids", []) if str(case_id)}
        applicable_case_ids = (capability_case_ids or target_case_ids) & target_case_ids
        label_parts = [
            str(capability.get("action_group", "") or ""),
            str(capability.get("target_path", "") or ""),
        ]
        label = ":".join(filter(None, label_parts))
        block = f"[{label}]\n{intervention}" if label else intervention
        for case_id in applicable_case_ids:
            excerpts.setdefault(case_id, []).append(block)
    return {case_id: _bounded_candidate_text("\n\n".join(blocks)) for case_id, blocks in excerpts.items() if blocks}


def _bounded_candidate_text(value: str, limit: int = 6000) -> str:
    if len(value) <= limit:
        return value
    half = limit // 2
    return f"{value[:half]}\n... candidate patch omitted ...\n{value[-half:]}"


def _average_case_scores(scores: dict[str, float], case_ids: set[str]) -> float:
    values = [scores[case_id] for case_id in case_ids if case_id in scores]
    return sum(values) / len(values) if values else 0.0


def _capability_target_case_ids(
    capabilities: list[dict[str, Any]],
    *,
    fallback_target_case_ids: set[str],
) -> set[str]:
    target_case_ids: set[str] = set()
    for capability in capabilities:
        if capability.get("operation") not in {"add", "modify"}:
            continue
        for case_id in capability.get("target_case_ids") or []:
            if str(case_id):
                target_case_ids.add(str(case_id))
    return target_case_ids or set(fallback_target_case_ids)


def _eval_ref_complete(path: Path) -> bool:
    if not path.is_file():
        return False
    payload = _read_yaml(path)
    cases = payload.get("cases", [])
    return bool(cases) and all(
        isinstance(case, dict) and Path(str(case.get("result_path", ""))).is_file() for case in cases
    )


def _eval_has_errors(eval_ref_path: str) -> bool:
    return bool(_error_case_ids(eval_ref_path))


def _error_case_ids(eval_ref_path: str | Path) -> set[str]:
    payload = _read_yaml(eval_ref_path)
    error_case_ids: set[str] = set()
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        if case_id and str(case.get("status", "")).lower() == "error":
            error_case_ids.add(case_id)
    return error_case_ids


def _skipped_case_ids(eval_ref_path: str | Path) -> set[str]:
    payload = _read_yaml(eval_ref_path)
    skipped_case_ids: set[str] = set()
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        metadata = case.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        skipped = str(case.get("status", "")).lower() == "skipped" or metadata.get("infrastructure_skip") is True
        if case_id and skipped:
            skipped_case_ids.add(case_id)
    return skipped_case_ids


def _invoked_tool_names(eval_ref_path: str) -> set[str]:
    invoked_names: set[str] = set()
    for names in _invoked_tool_names_by_case(eval_ref_path).values():
        invoked_names.update(names)
    return invoked_names


def _invoked_tool_names_by_case(eval_ref_path: str) -> dict[str, set[str]]:
    names_by_case: dict[str, set[str]] = {}
    payload = _read_yaml(eval_ref_path)
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        if not case_id:
            continue
        names = names_by_case.setdefault(case_id, set())
        if _task_start_triggered_skill_names(case):
            names.add("skill_tool")
        for trace in _case_usage_traces(case):
            _collect_tool_names(trace, names)
            _collect_trajectory_dir_usage(trace, tool_names=names)
    return names_by_case


def _invoked_skill_names(eval_ref_path: str) -> set[str]:
    invoked_names: set[str] = set()
    for names in _invoked_skill_names_by_case(eval_ref_path).values():
        invoked_names.update(names)
    return invoked_names


def _invoked_skill_names_by_case(eval_ref_path: str) -> dict[str, set[str]]:
    names_by_case: dict[str, set[str]] = {}
    payload = _read_yaml(eval_ref_path)
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        if not case_id:
            continue
        names = names_by_case.setdefault(case_id, set())
        names.update(_task_start_triggered_skill_names(case))
        for trace in _case_usage_traces(case):
            _collect_skill_names(trace, names)
            _collect_trajectory_dir_usage(trace, skill_names=names)
    return names_by_case


def _pre_edit_invoked_names_by_case(
    eval_ref_path: str,
    *,
    action_group: str,
    allow_later_edit: bool = False,
) -> tuple[dict[str, set[str]], dict[str, int]]:
    """Return capability completions that preceded the first persistent edit."""
    names_by_case: dict[str, set[str]] = {}
    first_edit_steps_by_case: dict[str, int] = {}
    payload = _read_yaml(eval_ref_path)
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        if not case_id:
            continue
        names = names_by_case.setdefault(case_id, set())
        triggered_skills = _task_start_triggered_skill_names(case)
        if action_group == "skill" and not allow_later_edit:
            names.update(triggered_skills)
        elif triggered_skills and not allow_later_edit:
            names.add("skill_tool")
        kwargs = {
            "tool_names": names if action_group == "tool" else None,
            "skill_names": names if action_group == "skill" else None,
            "allow_later_edit": allow_later_edit,
        }
        edit_steps: list[int] = []
        for trace in _case_usage_traces(case):
            step = collect_pre_edit_successful_usage(trace, **kwargs)
            if step is not None:
                edit_steps.append(step)
            trajectory_dir = Path(str(trace.get("trajectory_dir", "") or ""))
            if trajectory_dir.is_dir():
                for member_trace_path in trajectory_dir.glob("*.jsonl"):
                    step = collect_jsonl_pre_edit_successful_usage(
                        member_trace_path,
                        **kwargs,
                    )
                    if step is not None:
                        edit_steps.append(step)
        if edit_steps:
            first_edit_steps_by_case[case_id] = min(edit_steps)
            if allow_later_edit and triggered_skills:
                if action_group == "skill":
                    names.update(triggered_skills)
                else:
                    names.add("skill_tool")
    return names_by_case, first_edit_steps_by_case


def _case_usage_traces(case: dict[str, Any]) -> list[dict[str, Any]]:
    """Load the adapter trace plus any structured normalized trace it references."""
    trace = _read_json(str(case.get("trace_path", "") or ""))
    traces = [trace]
    behavior = trace.get("behavior_trace", {}) if isinstance(trace.get("behavior_trace"), dict) else {}
    normalized_path = str(behavior.get("normalized_trace_path", "") or "")
    if normalized_path:
        normalized = _read_json(normalized_path)
        if normalized and normalized != trace:
            traces.append(normalized)
    return traces


def _task_start_triggered_skill_names(case: dict[str, Any]) -> set[str]:
    """Read successful natural task-start Skill delivery from case metadata."""
    result = _read_json(str(case.get("result_path", "") or ""))
    execution = result.get("metadata", {}).get("execution", {}) if isinstance(result.get("metadata"), dict) else {}
    triggers = execution.get("skill_triggers", []) if isinstance(execution, dict) else []
    names: set[str] = set()
    for trigger in triggers if isinstance(triggers, list) else []:
        if not isinstance(trigger, dict) or trigger.get("delivered") is not True:
            continue
        name = str(trigger.get("selected_skill_name", "") or "").strip()
        if name:
            names.add(name)
    return names


def _nonpassing_case_ids(eval_ref_path: str) -> set[str]:
    payload = _read_yaml(eval_ref_path)
    case_ids: set[str] = set()
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id", "") or "")
        score = _number(case.get("score"))
        status = str(case.get("status", "") or "").lower()
        metadata = case.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        if status == "skipped" or metadata.get("infrastructure_skip") is True:
            continue
        status_failed = status in {"failed", "error"}
        explicit_passed = _llm_case_passed(case)
        if metadata.get("score_mode") == "continuous":
            explicit_passed = None
        elif metadata.get("evaluation_method") == "llm_as_judge":
            result = _read_json(str(case.get("result_path", "")))
            if result.get("evaluation", {}).get("metadata", {}).get("score_mode") == "continuous":
                explicit_passed = None
        score_failed = (not explicit_passed) if explicit_passed is not None else (score is not None and score < 1.0)
        if score is None:
            score_failed = _eval_case_explicit_passed(case) is False
        if case_id and (status_failed or score_failed):
            case_ids.add(case_id)
    return case_ids


def _llm_case_passed(case: dict[str, Any]) -> bool | None:
    """LLM graders apply their configured threshold without rewriting numeric scores."""
    metadata = case.get("metadata", {})
    if isinstance(metadata, dict) and metadata.get("evaluation_method") == "llm_as_judge":
        return _eval_case_explicit_passed(case)
    return None


def _passing_case_ids(eval_ref_path: str | Path) -> set[str]:
    passing: set[str] = set()
    for case in _read_yaml(eval_ref_path).get("cases", []):
        if not isinstance(case, dict) or str(case.get("status", "")).lower() in {"failed", "error", "skipped"}:
            continue
        metadata = case.get("metadata", {})
        if isinstance(metadata, dict) and metadata.get("infrastructure_skip") is True:
            continue
        explicit = _llm_case_passed(case)
        score = _number(case.get("score"))
        passed = explicit if explicit is not None else score is not None and score >= 1.0
        if passed and case.get("case_id"):
            passing.add(str(case["case_id"]))
    return passing


def _eval_case_explicit_passed(case: dict[str, Any]) -> bool | None:
    metadata = case.get("metadata", {})
    metadata = metadata if isinstance(metadata, dict) else {}
    value = metadata.get("evaluation_passed")
    return value if isinstance(value, bool) else None


def _classify_gate_failure(
    *,
    accepted: bool,
    reason: str,
    target_case_ids: set[str],
    candidate_case_scores: dict[str, float],
    first_edit_steps_by_case: dict[str, int],
    missing_skill_invocations: list[dict[str, str]],
    verifier_deltas_by_case: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Classify why a candidate failed so the next surface can change."""
    if accepted:
        return ""
    if "inconclusive" in reason or "error_cases" in reason:
        return "infrastructure_or_evidence_failure"
    if missing_skill_invocations:
        return "natural_skill_activation_failure"
    if any(delta.get("newly_passed_fail_to_pass") for delta in (verifier_deltas_by_case or {}).values()):
        return "partial_contract_progress"

    failed_targets = {case_id for case_id in target_case_ids if candidate_case_scores.get(case_id, 0.0) < 1.0}
    if failed_targets and failed_targets - set(first_edit_steps_by_case):
        return "execution_convergence_failure"
    if failed_targets:
        return "semantic_non_reproduction"
    if "retention" in reason:
        return "regression_or_retention_failure"
    if "not_invoked" in reason or "invoked_outside_activation_window" in reason:
        return "capability_activation_failure"
    return "score_non_improvement"


def _classify_replay_outcome(
    gate: dict[str, Any],
    eval_ref_path: str,
) -> dict[str, Any]:
    """Compare a provisional target with the epoch replay trajectory."""
    target_case_ids = {str(case_id) for case_id in gate.get("target_case_ids", []) if str(case_id)}
    failed_target_case_ids = sorted(target_case_ids - _passing_case_ids(eval_ref_path))
    _, first_edit_steps = _pre_edit_invoked_names_by_case(
        eval_ref_path,
        action_group="skill",
    )
    if set(failed_target_case_ids) - set(first_edit_steps):
        failure_class = "execution_convergence_failure"
    elif failed_target_case_ids:
        failure_class = "semantic_non_reproduction"
    else:
        failure_class = "score_non_improvement"
    return {
        "status": "failed",
        "eval_ref_path": eval_ref_path,
        "failed_target_case_ids": failed_target_case_ids,
        "first_persistent_edit_step_by_case": first_edit_steps,
        "failure_class": failure_class,
    }


def _select_gate_from_epoch_checkpoint(
    gate: dict[str, Any],
    *,
    full_eval_ref: str,
    error_case_ids: set[str],
    machine_evidence_case_ids: set[str],
) -> dict[str, Any]:
    """Select one provisional change from the single epoch-wide replay.

    The epoch replay evaluates the cumulative Harness once. Selection is then
    candidate-local: a change survives only when its own targets still pass and
    its runtime capability was actually used where applicable. Unrelated case
    outcomes remain audit evidence; they cannot establish that this candidate
    caused a regression. Whether the epoch may still be adopted is decided
    separately by the global promotion gate, which replays the final filtered
    artifact when one was materialized.
    """
    target_case_ids = {str(case_id) for case_id in gate.get("target_case_ids", []) if str(case_id)}
    inconclusive_target_case_ids = sorted(target_case_ids & (error_case_ids | machine_evidence_case_ids))
    if inconclusive_target_case_ids:
        return {
            "retained": False,
            "reason": "candidate_target_inconclusive_at_epoch_checkpoint",
            "failure_class": "infrastructure_or_evidence_failure",
            "failed_target_case_ids": [],
            "inconclusive_target_case_ids": inconclusive_target_case_ids,
            "missing_runtime_invocations": [],
            "correlated_regression_case_ids": [],
        }
    failed_target_case_ids = sorted(target_case_ids - _passing_case_ids(full_eval_ref))
    if failed_target_case_ids:
        replay = _classify_replay_outcome(gate, full_eval_ref)
        return {
            "retained": False,
            "reason": "candidate_failed_target_replay_checkpoint",
            "failure_class": replay["failure_class"],
            "failed_target_case_ids": failed_target_case_ids,
            "missing_runtime_invocations": [],
            "correlated_regression_case_ids": [],
        }

    invoked_by_group = {
        "skill": _invoked_skill_names_by_case(full_eval_ref),
        "tool": _invoked_tool_names_by_case(full_eval_ref),
    }
    missing_runtime_invocations: list[dict[str, str]] = []
    for capability in gate.get("capabilities", []):
        if not isinstance(capability, dict):
            continue
        action_group = str(capability.get("action_group", "") or "")
        runtime_name = str(capability.get("runtime_name", "") or "")
        capability_targets = {
            str(case_id) for case_id in capability.get("target_case_ids", []) if str(case_id)
        } or target_case_ids
        if action_group == "prompt":
            continue
        if action_group not in invoked_by_group or not runtime_name:
            continue
        names_match = _skill_names_match if action_group == "skill" else _tool_names_match
        invoked_names_by_case = invoked_by_group[action_group]
        for case_id in sorted(capability_targets):
            if not any(names_match(runtime_name, invoked) for invoked in invoked_names_by_case.get(case_id, set())):
                missing_runtime_invocations.append(
                    {
                        "runtime_name": runtime_name,
                        "target_case_id": case_id,
                    }
                )
    if missing_runtime_invocations:
        incomplete = inconclusive_capability_cases(full_eval_ref, missing_runtime_invocations)
        if incomplete:
            return {
                "retained": False,
                "reason": "candidate_target_inconclusive_at_epoch_checkpoint",
                "failure_class": "infrastructure_or_evidence_failure",
                "failed_target_case_ids": [],
                "inconclusive_target_case_ids": sorted(incomplete),
                "missing_runtime_invocations": [],
                "correlated_regression_case_ids": [],
            }
        return {
            "retained": False,
            "reason": "candidate_capability_not_used_at_epoch_checkpoint",
            "failure_class": "capability_activation_failure",
            "failed_target_case_ids": [],
            "missing_runtime_invocations": missing_runtime_invocations,
            "correlated_regression_case_ids": [],
        }
    return {
        "retained": True,
        "reason": "candidate_effect_retained_after_epoch_checkpoint",
        "failure_class": "",
        "failed_target_case_ids": [],
        "missing_runtime_invocations": [],
        "correlated_regression_case_ids": [],
    }


_PROMOTION_SCORE_EPSILON = 1e-9


def _globally_promotable(
    *,
    selected_eval_ref: str,
    previous_best_eval_ref: str,
    previous_best_score: float | None,
) -> tuple[bool, str]:
    """Decide whether the epoch's final artifact may become the new global best.

    Candidate-local retention only proves a change still helps its own
    targets; it cannot certify the whole Harness version. Promotion requires
    the final selected artifact to be non-regressing against the previous
    best: the average score must not drop, and every case the previous best
    passed must still pass. The epsilon only absorbs judge float noise; a
    real regression differs by at least one whole case score.
    """
    selected_score = _eval_score(selected_eval_ref)
    if previous_best_score is not None and selected_score < previous_best_score - _PROMOTION_SCORE_EPSILON:
        return False, "selected_score_regressed"
    if previous_best_eval_ref:
        previous_passing = _passing_case_ids(previous_best_eval_ref)
        if previous_passing - _passing_case_ids(selected_eval_ref):
            return False, "protected_case_regressed"
    return True, "selected_global_non_regression"


def _reject_mixed_opaque_snapshot_selection(
    gates: list[dict[str, Any]],
    selections: list[dict[str, Any]],
) -> bool:
    """Reject an opaque epoch when only some cumulative snapshots survive."""
    if len(gates) != len(selections):
        raise ValueError("opaque snapshot gates and selections must be paired")
    opaque = any(str(gate.get("composition_mode", "") or "") == "opaque_snapshot" for gate in gates)
    mixed = bool(
        opaque
        and any(bool(selection.get("retained")) for selection in selections)
        and any(not bool(selection.get("retained")) for selection in selections)
    )
    if not mixed:
        return False
    # PolicyHarness candidates are cumulative filesystem snapshots. Removing
    # one action while keeping a later snapshot would retain rejected bytes.
    # Reject the epoch atomically until an opaque composer/replay exists.
    for selection in selections:
        selection.update(
            {
                "retained": False,
                "reason": "epoch_opaque_snapshot_partial_retention_unsupported",
                "failure_class": "regression_or_retention_failure",
            }
        )
    return True


def _materialize_checkpoint_filtered_harness(
    *,
    output_dir: Path,
    epoch: int,
    base_harness_refs_path: str,
    replayed_harness_refs_path: str,
    retained_gates: list[dict[str, Any]],
    removed_gates: list[dict[str, Any]],
    full_eval_ref_path: str,
) -> str:
    """Compose retained changes onto the epoch's safe starting Harness."""
    base_refs = Path(base_harness_refs_path).expanduser().resolve()
    replayed_refs = Path(replayed_harness_refs_path).expanduser().resolve()
    base_payload = _read_yaml(base_refs)
    base_roles = base_payload.get("harness_refs", {})
    if not isinstance(base_roles, dict) or not base_roles:
        raise RuntimeError("Cannot filter epoch checkpoint: base refs contain no harness_refs")

    selection_root = output_dir / "epoch_selections" / f"e{epoch:03d}"
    staging_root = selection_root.with_name(f"{selection_root.name}.filter_tmp")
    if staging_root.exists():
        shutil.rmtree(staging_root)
    staging_root.mkdir(parents=True, exist_ok=True)
    staged_roles: dict[str, Path] = {}
    try:
        for role, raw_source in sorted(base_roles.items()):
            source = Path(str(raw_source)).expanduser().resolve()
            if not source.is_dir():
                raise RuntimeError(
                    f"Cannot filter epoch checkpoint role '{role}': source package does not exist: {source}"
                )
            role_dir = staging_root / "harnesses" / _checkpoint_role_dir_name(str(role))
            shutil.copytree(source, role_dir)
            # Seed H0 declarations before composing; syncing a delta-only
            # registry would otherwise erase the baseline capabilities.
            prepare_plugin_registries(role_dir)
            staged_roles[str(role)] = role_dir

        retained_records: list[dict[str, str]] = []
        for gate in retained_gates:
            candidate_roles = _checkpoint_harness_role_paths(str(gate.get("candidate_harness_refs_path", "") or ""))
            for capability in gate.get("capabilities", []):
                if not isinstance(capability, dict):
                    continue
                role = str(capability.get("role", "") or "")
                if role not in staged_roles and len(staged_roles) == 1:
                    role = next(iter(staged_roles))
                target_rel = _checkpoint_relative_path(str(capability.get("target_path", "") or ""))
                if not role or role not in staged_roles or not target_rel:
                    raise RuntimeError(
                        "Cannot filter epoch checkpoint capability without a "
                        f"resolvable role and target path: {capability}"
                    )
                operation = str(capability.get("operation", "") or "")
                action_group = str(capability.get("action_group", "") or "")
                runtime_name = str(capability.get("runtime_name", "") or "")
                candidate_role = candidate_roles.get(role)
                if candidate_role is None and len(candidate_roles) == 1:
                    candidate_role = next(iter(candidate_roles.values()))
                if operation in {"add", "modify"}:
                    if candidate_role is None:
                        raise RuntimeError(
                            "Cannot compose retained capability without its "
                            f"candidate role package: {role}:{target_rel}"
                        )
                    _checkpoint_copy_capability(
                        staged_roles[role],
                        candidate_role,
                        action_group=action_group,
                        target_rel=target_rel,
                        runtime_name=runtime_name,
                    )
                elif operation == "remove":
                    _checkpoint_remove_added_capability(
                        staged_roles[role],
                        action_group=action_group,
                        target_rel=target_rel,
                        runtime_name=runtime_name,
                    )
                else:
                    raise RuntimeError(
                        "Checkpoint filtering supports retained add/modify/remove "
                        f"capabilities, got {action_group}:{operation}"
                    )
                retained_records.append(
                    {
                        "action_id": str(capability.get("action_id", "") or ""),
                        "role": role,
                        "action_group": action_group,
                        "operation": operation,
                        "target_path": target_rel,
                    }
                )

        for role_dir in staged_roles.values():
            synchronize_plugin_manifest(role_dir)
            manifest = role_dir / "manifest.json"
            if manifest.is_file():
                load_plugin_package(manifest)

        if selection_root.exists():
            shutil.rmtree(selection_root)
        staging_root.replace(selection_root)
    except Exception:
        if staging_root.exists():
            shutil.rmtree(staging_root)
        raise

    removed_records: list[dict[str, str]] = []
    for gate in removed_gates:
        for capability in gate.get("capabilities", []):
            if not isinstance(capability, dict):
                continue
            removed_records.append(
                {
                    "action_id": str(capability.get("action_id", "") or ""),
                    "role": str(capability.get("role", "") or ""),
                    "action_group": str(capability.get("action_group", "") or ""),
                    "operation": str(capability.get("operation", "") or ""),
                    "target_path": _checkpoint_relative_path(str(capability.get("target_path", "") or "")),
                }
            )
    selected_roles = {role: str(selection_root / "harnesses" / path.name) for role, path in staged_roles.items()}
    selected_payload = dict(base_payload)
    role_results = {
        role: {
            "status": "checkpoint_filtered",
            "before_harness_ref_path": str(base_roles[role]),
            "after_harness_ref_path": selected_roles[role],
        }
        for role in sorted(selected_roles)
    }
    role_identities: list[dict[str, Any]] = []
    for raw_role in base_payload.get("roles", []):
        if not isinstance(raw_role, dict):
            continue
        identity = dict(raw_role)
        role_name = str(identity.get("member_name") or identity.get("role") or "")
        if role_name in selected_roles:
            identity["harness_ref_path"] = selected_roles[role_name]
        role_identities.append(identity)
    selected_payload.update(
        {
            "source_harness_refs_path": str(base_refs),
            "harness_refs": selected_roles,
            "promotion_status": "checkpoint_filtered",
            "role_results": role_results,
            "checkpoint_filter": {
                "full_eval_ref_path": full_eval_ref_path,
                "replayed_harness_refs_path": str(replayed_refs),
                "post_checkpoint_replay_performed": False,
                "retained_action_ids": _capability_action_ids(retained_gates),
                "retained_actions": retained_records,
                "removed_actions": removed_records,
            },
        }
    )
    if role_identities:
        selected_payload["roles"] = role_identities
    selected_ref_path = selection_root / "harness_refs.yaml"
    _write_yaml_atomic(selected_ref_path, selected_payload)
    _validate_single_harness_refs(str(selected_ref_path))
    return str(selected_ref_path)


def _checkpoint_harness_role_paths(refs_path: str) -> dict[str, Path]:
    payload = _read_yaml(refs_path)
    refs = payload.get("harness_refs", {})
    if not isinstance(refs, dict):
        return {}
    return {str(role): Path(str(path)).expanduser().resolve() for role, path in refs.items() if str(role) and str(path)}


def _checkpoint_role_dir_name(role: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "_" for char in role).strip("_")
    digest = hashlib.sha256(role.encode("utf-8")).hexdigest()[:8]
    return f"{normalized or 'role'}_{digest}"


def _checkpoint_relative_path(raw_path: str) -> str:
    normalized = raw_path.strip().replace("\\", "/")
    path = Path(normalized)
    if not normalized or path.is_absolute() or ".." in path.parts:
        return ""
    return Path(*path.parts).as_posix()


def _checkpoint_remove_added_capability(
    harness_root: Path,
    *,
    action_group: str,
    target_rel: str,
    runtime_name: str,
) -> None:
    if action_group == "config":
        _checkpoint_remove_path(harness_root, "runtime.yaml")
        return
    if action_group == "skill":
        parts = Path(target_rel).parts
        skill_root = Path(parts[0], parts[1]).as_posix() if len(parts) >= 2 and parts[0] == "skills" else target_rel
        _checkpoint_remove_path(harness_root, skill_root)
        _checkpoint_remove_manifest_entries(
            harness_root / "skills" / "skills.yaml",
            list_key="skills",
            target_rel=skill_root,
            runtime_name=runtime_name,
            exact_only=True,
        )
        return
    if action_group == "prompt":
        _checkpoint_remove_path(harness_root, target_rel)
        _checkpoint_remove_prompt_entry(
            harness_root / "prompt_sections" / "sections.yaml",
            target_rel=target_rel,
            section_name=runtime_name,
        )
        return
    if action_group in {"tool", "rail"}:
        registry = f"{action_group}s"
        manifest_name = f"{registry}/{registry}.yaml"
        if target_rel == manifest_name:
            raise RuntimeError(f"Cannot remove an added {action_group} whose target is only {manifest_name}")
        _checkpoint_remove_path(harness_root, target_rel)
        _checkpoint_remove_manifest_entries(
            harness_root / manifest_name,
            list_key=registry,
            target_rel=target_rel,
            runtime_name=runtime_name,
        )
        return
    raise RuntimeError(f"Checkpoint filtering does not support action_group={action_group!r}")


def _checkpoint_copy_capability(
    harness_root: Path,
    candidate_harness_root: Path,
    *,
    action_group: str,
    target_rel: str,
    runtime_name: str,
) -> None:
    if action_group == "config":
        _checkpoint_copy_path(harness_root, candidate_harness_root, "runtime.yaml")
        return
    copy_rel = target_rel
    manifest_name = ""
    manifest_key = ""
    if action_group == "skill":
        parts = Path(target_rel).parts
        copy_rel = Path(parts[0], parts[1]).as_posix() if len(parts) >= 2 and parts[0] == "skills" else target_rel
        manifest_name = "skills/skills.yaml"
        manifest_key = "skills"
    elif action_group == "prompt":
        manifest_name = "prompt_sections/sections.yaml"
        manifest_key = "sections"
    elif action_group in {"tool", "rail"}:
        manifest_key = f"{action_group}s"
        manifest_name = f"{manifest_key}/{manifest_key}.yaml"
    else:
        raise RuntimeError(f"Checkpoint filtering does not support action_group={action_group!r}")

    if target_rel != manifest_name:
        _checkpoint_copy_path(
            harness_root,
            candidate_harness_root,
            copy_rel,
        )
    _checkpoint_copy_manifest_entries(
        harness_root / manifest_name,
        candidate_harness_root / manifest_name,
        list_key=manifest_key,
        target_rel=copy_rel,
        runtime_name=runtime_name,
    )


def _checkpoint_copy_path(
    harness_root: Path,
    source_harness_root: Path,
    target_rel: str,
) -> None:
    destination = harness_root / target_rel
    source = source_harness_root / target_rel
    if not source.exists():
        raise RuntimeError(f"Cannot compose retained capability: source path is missing: {source}")
    _checkpoint_remove_path(harness_root, target_rel)
    if source.is_dir():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, destination)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def _checkpoint_copy_manifest_entries(
    destination: Path,
    source: Path,
    *,
    list_key: str,
    target_rel: str,
    runtime_name: str,
) -> None:
    native_manifest = source.parent.parent / "manifest.json"
    if native_manifest.is_file():
        # Published native candidates need not carry RSI's editable sidecars.
        source_data = json.loads(native_manifest.read_text(encoding="utf-8"))
        native_key = "prompt_sections" if list_key == "sections" else list_key
        source_entries = source_data.get(native_key, [])
    elif source.is_file():
        source_data = yaml.safe_load(source.read_text(encoding="utf-8"))
        source_entries = source_data.get(list_key, []) if isinstance(source_data, dict) else source_data
    else:
        return
    if not isinstance(source_entries, list):
        source_entries = [source_entries]

    def matches(entry: Any) -> bool:
        if isinstance(entry, str):
            return _checkpoint_manifest_path_matches(
                entry,
                target_rel,
                exact_only=True,
            )
        if not isinstance(entry, dict):
            return False
        if runtime_name and str(entry.get("name", "") or "") == runtime_name:
            return True
        return any(
            _checkpoint_manifest_path_matches(
                str(entry.get(key, "") or ""),
                target_rel,
                exact_only=True,
            )
            for key in ("file", "file_path", "path", "dir")
        )

    selected = [entry for entry in source_entries if matches(entry)]
    if not selected:
        raise RuntimeError(
            "Cannot compose retained capability: candidate manifest has no "
            f"matching entry for {runtime_name or target_rel}"
        )

    if destination.is_file():
        destination_data = yaml.safe_load(destination.read_text(encoding="utf-8"))
    else:
        destination_data = {list_key: []}
    if isinstance(destination_data, dict):
        destination_entries = destination_data.get(list_key, [])
    elif isinstance(destination_data, list):
        destination_entries = destination_data
        destination_data = {list_key: destination_entries}
    else:
        destination_entries = []
        destination_data = {list_key: destination_entries}
    if not isinstance(destination_entries, list):
        destination_entries = [destination_entries]
    position = next(
        (index for index, entry in enumerate(destination_entries) if matches(entry)),
        len(destination_entries),
    )
    destination_entries = [entry for entry in destination_entries if not matches(entry)]
    destination_entries[position:position] = selected
    destination_data[list_key] = destination_entries
    _write_yaml_atomic(destination, destination_data)


def _checkpoint_remove_path(harness_root: Path, target_rel: str) -> None:
    target = harness_root / target_rel
    if target.is_dir():
        shutil.rmtree(target)
    elif target.exists():
        target.unlink()


def _checkpoint_remove_prompt_entry(
    manifest: Path,
    *,
    target_rel: str,
    section_name: str,
) -> None:
    if not manifest.is_file():
        return
    data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        key = "sections" if "sections" in data else "prompt_sections"
        entries = data.get(key, [])
    elif isinstance(data, list):
        key = "sections"
        entries = data
        data = {key: entries}
    else:
        return
    if not isinstance(entries, list):
        entries = [entries]
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        name_matches = section_name and str(entry.get("name", "") or "") == section_name
        path_matches = _checkpoint_manifest_path_matches(
            str(entry.get("file") or entry.get("path") or ""),
            target_rel,
            exact_only=True,
        )
        if not name_matches and not path_matches:
            kept.append(entry)
    data[key] = kept
    _write_yaml_atomic(manifest, data)


def _checkpoint_remove_manifest_entries(
    manifest: Path,
    *,
    list_key: str,
    target_rel: str,
    runtime_name: str,
    exact_only: bool = False,
) -> None:
    if not manifest.is_file():
        return
    data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        entries = data.get(list_key, [])
    elif isinstance(data, list):
        entries = data
        data = {list_key: entries}
    else:
        return
    if not isinstance(entries, list):
        entries = [entries]

    def matches(entry: Any) -> bool:
        if isinstance(entry, str):
            return _checkpoint_manifest_path_matches(
                entry,
                target_rel,
                exact_only=exact_only,
            )
        if not isinstance(entry, dict):
            return False
        if runtime_name and str(entry.get("name", "") or "") == runtime_name:
            return True
        return any(
            _checkpoint_manifest_path_matches(
                str(entry.get(key, "") or ""),
                target_rel,
                exact_only=exact_only,
            )
            for key in ("file", "file_path", "path", "dir")
        )

    data[list_key] = [entry for entry in entries if not matches(entry)]
    _write_yaml_atomic(manifest, data)


def _checkpoint_manifest_path_matches(
    raw_path: str,
    target_rel: str,
    *,
    exact_only: bool,
) -> bool:
    normalized = _checkpoint_relative_path(raw_path)
    target = _checkpoint_relative_path(target_rel)
    if not normalized or not target:
        return False
    if normalized == target:
        return True
    if exact_only:
        return False
    return normalized.startswith(f"{target}/") or target.startswith(f"{normalized}/")


def _missing_capability_invocations(
    capabilities: list[dict[str, Any]],
    *,
    action_group: str,
    invoked_names_by_case: dict[str, set[str]],
    fallback_target_case_ids: set[str],
    names_match: Any,
    later_edit_names_by_case: dict[str, set[str]] | None = None,
) -> list[dict[str, str]]:
    missing: list[dict[str, str]] = []
    for capability in capabilities:
        runtime_name = str(capability.get("runtime_name", "") or "")
        if (
            capability.get("action_group") != action_group
            or capability.get("operation") not in {"add", "modify"}
            or not runtime_name
        ):
            continue
        target_case_ids = {
            str(case_id) for case_id in capability.get("target_case_ids", []) if str(case_id)
        } or fallback_target_case_ids
        eligible_names = invoked_names_by_case
        if capability.get("activation_phase") in {"post_diagnosis", "pre_submission"}:
            eligible_names = later_edit_names_by_case or {}
        for case_id in sorted(target_case_ids):
            invoked_names = eligible_names.get(case_id, set())
            if not any(names_match(runtime_name, invoked) for invoked in invoked_names):
                missing.append(
                    {
                        "runtime_name": runtime_name,
                        "target_case_id": case_id,
                    }
                )
    return missing


def _missing_invocations_were_late(
    missing_invocations: list[dict[str, str]],
    invoked_names_by_case: dict[str, set[str]],
    *,
    names_match: Any,
) -> bool:
    return any(
        any(
            names_match(item["runtime_name"], invoked)
            for invoked in invoked_names_by_case.get(item["target_case_id"], set())
        )
        for item in missing_invocations
    )


def _collect_tool_names(value: Any, names: set[str]) -> None:
    collect_successful_tool_names(value, names)


def _collect_skill_names(value: Any, names: set[str]) -> None:
    collect_successful_skill_names(value, names)


def _collect_trajectory_dir_usage(
    trace: dict[str, Any],
    *,
    tool_names: set[str] | None = None,
    skill_names: set[str] | None = None,
) -> None:
    trajectory_dir = Path(str(trace.get("trajectory_dir", "") or ""))
    if not trajectory_dir.is_dir():
        return
    for member_trace_path in trajectory_dir.glob("*.jsonl"):
        collect_jsonl_successful_usage(
            member_trace_path,
            tool_names=tool_names,
            skill_names=skill_names,
        )


def _capability_runtime_name(action_group: str, target_path: str) -> str:
    if not target_path:
        return ""
    normalized = Path(target_path.replace("\\", "/"))
    if action_group == "skill" and normalized.name.lower() == "skill.md":
        return normalized.parent.name
    return normalized.stem


def _failed_machine_evidence(eval_ref_path: str) -> list[str]:
    failures: list[str] = []
    payload = _read_yaml(eval_ref_path)
    for case in payload.get("cases", []):
        if not isinstance(case, dict):
            continue
        result = _read_json(str(case.get("result_path", "") or ""))
        metadata = (result.get("evaluation") or {}).get("metadata") or {}
        evidence = metadata.get("artifact_runtime_evidence") or {}
        for observation in evidence.get("observations", []) if isinstance(evidence, dict) else []:
            if isinstance(observation, dict) and str(observation.get("status", "")).lower() in {"failed", "error"}:
                failures.append(f"{case.get('case_id', 'unknown')}:{observation.get('type', 'machine_evidence')}")
    return sorted(set(failures))


def _machine_evidence_case_ids(failures: list[str]) -> set[str]:
    return {failure.split(":", 1)[0] for failure in failures if failure.split(":", 1)[0]}


def _tool_names_match(planned: str, invoked: str) -> bool:
    def canonical(value: str) -> str:
        return value.strip().lower().replace("-", "_").removesuffix("_tool")

    return bool(canonical(planned)) and canonical(planned) == canonical(invoked)


def _skill_names_match(planned: str, invoked: str) -> bool:
    def canonical(value: str) -> str:
        return value.strip().lower().replace("-", "_")

    return bool(canonical(planned)) and canonical(planned) == canonical(invoked)


def _build_report(state: dict[str, Any], dataset: DatasetArtifact) -> dict[str, Any]:
    accepted = [gate for gate in state["candidate_gates"] if gate.get("accepted") and gate.get("status") == "accepted"]
    analysis_failures = list(state.get("analysis_failures", []))
    analysis_failures.extend(
        {
            **gate["candidate_failure_analysis_error"],
            "epoch": gate.get("epoch"), "batch_index": gate.get("batch_index"),
            "batch_attempt_index": gate.get("batch_attempt_index"),
            "candidate_eval_ref_path": gate.get("candidate_eval_ref_path", ""),
            "target_case_ids": gate.get("target_case_ids", []),
        }
        for gate in state["candidate_gates"]
        if gate.get("candidate_failure_analysis_status") == "unavailable"
    )
    return {
        "task_id": state.get("task_id", ""),
        "mode": "single_harness_benchmark",
        "status": state["status"],
        "max_iteration": state.get("max_iteration"),
        "iteration": len(state["epoch_checkpoints"]),
        "usage": state.get("usage"),
        "model_calls_path": state.get("model_calls_path", ""),
        "dataset_id": dataset.dataset_id,
        "dataset_cases": dataset.cases,
        "allowed_action_groups": state["allowed_action_groups"],
        "allowed_prompt_surfaces": state["allowed_prompt_surfaces"],
        "completed_batch_count": len(state["completed_batches"]),
        "candidate_count": len(state["candidate_gates"]),
        "accepted_candidate_count": len(accepted),
        "analysis_unavailable_count": len(analysis_failures),
        "analysis_failures": analysis_failures,
        "baseline_score": state.get("baseline_score"),
        "baseline_eval_ref_path": state.get("baseline_eval_ref_path", ""),
        "best_score": state.get("best_score"),
        "best_reference_score": state.get("best_reference_score"),
        "best_reference_eval_ref_path": state.get("best_reference_eval_ref_path", ""),
        "historical_peak_score": state.get("historical_peak_score"),
        "promotion_policy": state.get("promotion_policy", {}),
        "best_improvement_proof": state.get("best_improvement_proof"),
        "best_eval_ref_path": state.get("best_eval_ref_path", ""),
        "best_harness_refs_path": state.get("best_harness_refs_path"),
        "published_harness_refs_path": state.get("published_harness_refs_path"),
        "publication_status": state.get("publication_status", "not_published"),
        "current_harness_refs_path": state.get("current_harness_refs_path"),
        "working_harness_refs_path": state.get("working_harness_refs_path"),
        "retained_case_ids": state.get("retained_case_ids", []),
        "epoch_checkpoints": state["epoch_checkpoints"],
        "candidate_gates": state["candidate_gates"],
        "improvement_instances": state.get("improvement_instances", {}),
        "candidate_feedback_ledger_path": state.get("candidate_feedback_ledger_path", ""),
        "improver_policy": state.get("improver_policy", {}),
        "optimization_journal_path": state.get("optimization_journal_path", ""),
        "lever_scoreboard_path": state.get("lever_scoreboard_path", ""),
        "lever_scoreboard": state.get("lever_scoreboard", {}),
    }


def _ensure_final_publication(*, state: dict[str, Any], output_dir: Path) -> None:
    """Copy the best gated harness to the stable standalone publish location."""
    output_dir = output_dir.expanduser().resolve()
    accepted_gates = [
        gate for gate in state.get("candidate_gates", []) if gate.get("accepted") and gate.get("status") == "accepted"
    ]
    policy_version = state.get("promotion_policy", {}).get("policy_version")
    continuous = policy_version in {"continuous_margin_v1", "continuous_two_stage_v2"}
    if continuous:
        from .promotion_policy import package_fingerprint

        proof = state.get("best_improvement_proof") or {}
        best_identity = package_fingerprint(str(state["best_harness_refs_path"]))
        if policy_version == "continuous_two_stage_v2":
            evaluation_field = "full_eval_ref_path"
        else:
            evaluation_field = "confirmation_eval_ref_path"
        matching_gates = []
        for gate in accepted_gates:
            same_refs = gate.get("candidate_harness_refs_path") == state["best_harness_refs_path"]
            same_eval = gate.get(evaluation_field) == state.get("best_eval_ref_path")
            same_proof = gate.get("improvement_proof") == proof
            qualified = proof.get("qualified") is True
            same_package = proof.get("package_fingerprint") == best_identity
            matched = same_refs and same_eval and same_proof
            if matched and qualified and same_package:
                matching_gates.append(gate)
        accepted_gates = matching_gates
        if policy_version == "continuous_two_stage_v2":
            engineering_gates = []
            for gate in accepted_gates:
                engineering_ok = gate.get("full_engineering_passed") is True
                checks_ok = gate.get("full_checks", {}).get("accepted") is True
                target_scope = proof.get("scope") == "target_cases"
                if engineering_ok and checks_ok and target_scope:
                    engineering_gates.append(gate)
            accepted_gates = engineering_gates
        if best_identity == package_fingerprint(str(state["source_harness_refs_path"])):
            accepted_gates = []
    if not accepted_gates:
        state["published_harness_refs_path"] = ""
        state["publication_status"] = "not_published_no_improvement"
        return

    existing_ref = Path(str(state.get("published_harness_refs_path", "") or ""))
    if existing_ref.is_file():
        _validate_single_harness_refs(str(existing_ref))
        existing_packages = [
            (existing_ref.parent / str(raw_path)).expanduser().resolve()
            for raw_path in _read_yaml(existing_ref).get("harness_refs", {}).values()
        ]
        if (
            existing_ref.resolve().is_relative_to(output_dir)
            and existing_packages
            and all(path.is_dir() and path.is_relative_to(output_dir) for path in existing_packages)
        ):
            if not continuous or package_fingerprint(str(existing_ref)) == best_identity:
                state["publication_status"] = "published"
                return

    best_refs_path = Path(str(state["best_harness_refs_path"])).expanduser().resolve()
    best_payload = _read_yaml(best_refs_path)
    harness_refs = best_payload.get("harness_refs", {})
    if not isinstance(harness_refs, dict) or not harness_refs:
        raise RuntimeError("Cannot publish final single harness: best refs contain no harness_refs")

    member_output_root = output_dir / "member_optimizations"
    # Optimizer worktrees may use a short sibling mh/ directory. Final
    # packages must stay inside run/ to satisfy the install boundary.
    path_layout = MemberOptimizerPathLayout(output_root=member_output_root, runtime_root=output_dir / "published")
    published_refs: dict[str, str] = {}
    for role, raw_source in sorted(harness_refs.items()):
        source = Path(str(raw_source)).expanduser().resolve()
        if not source.is_dir():
            raise RuntimeError(
                f"Cannot publish final single harness role '{role}': source package does not exist: {source}"
            )
        destination = path_layout.current_harness_dir(str(role))
        staging = destination.with_name(f"{destination.name}.publish_tmp")
        if not all(path.resolve().is_relative_to(output_dir) for path in (destination, staging)):
            raise RuntimeError("Cannot publish final single harness outside its run directory")
        path_layout.write_role_mapping(str(role))
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(source, staging)
        if (staging / "manifest.json").is_file():
            load_plugin_package(staging / "manifest.json")
        if destination.exists():
            shutil.rmtree(destination)
        staging.replace(destination)
        published_refs[str(role)] = str(destination)

    published_payload = dict(best_payload)
    published_roles = sorted(published_refs)
    published_role_results = {
        role: {
            "status": "published",
            "before_harness_ref_path": str(harness_refs[role]),
            "after_harness_ref_path": published_refs[role],
        }
        for role in published_roles
    }
    role_identities = []
    for raw_role in best_payload.get("roles", []):
        if not isinstance(raw_role, dict):
            continue
        role_identity = dict(raw_role)
        role_name = str(role_identity.get("member_name") or role_identity.get("role") or "")
        if role_name in published_refs:
            role_identity["harness_ref_path"] = published_refs[role_name]
        role_identities.append(role_identity)
    published_payload.update(
        {
            "source_harness_refs_path": str(best_refs_path),
            "harness_refs": published_refs,
            "published_roles": published_roles,
            "candidate_ready_roles": published_roles,
            "staged_roles": published_roles,
            "verified_roles": published_roles,
            "promoted_roles": published_roles,
            "promotion_status": "published",
            "role_results": published_role_results,
            "last_attempt": {
                "published_roles": published_roles,
                "failed_roles": [],
                "skipped_roles": [],
                "role_results": published_role_results,
            },
            "published_from_harness_refs_path": str(best_refs_path),
            "published_best_score": state.get("best_score"),
            "promotion_policy": state.get("promotion_policy", {}),
            "improvement_proof": state.get("best_improvement_proof"),
        }
    )
    if role_identities:
        published_payload["roles"] = role_identities
    published_ref_path = member_output_root / "current_harness_refs.yaml"
    _write_yaml_atomic(published_ref_path, published_payload)
    _validate_single_harness_refs(str(published_ref_path))
    state["published_harness_refs_path"] = str(published_ref_path)
    state["publication_status"] = "published"


def _read_yaml(path: str | Path) -> dict[str, Any]:
    target = Path(path).expanduser()
    if not target.is_file():
        return {}
    data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def _read_json(path: str | Path) -> dict[str, Any]:
    target = Path(path).expanduser()
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_yaml_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "IterativeSingleHarnessRequest",
    "IterativeSingleHarnessResult",
    "SingleHarnessIterativeOptimizationOrchestrator",
    "load_cases",
]


def _merge_repair_capabilities(
    previous: list[dict[str, Any]], current: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep the whole local patch accountable to activation and epoch retention."""
    merged = {(item.get("role"), item.get("target_path")): dict(item) for item in previous}
    for item in current:
        key = (item.get("role"), item.get("target_path"))
        value = dict(item)
        if merged.get(key, {}).get("operation") == "add" and value.get("operation") == "modify":
            value["operation"] = "add"
        merged[key] = value
    return list(merged.values())


def _candidate_can_continue_locally(gate: dict[str, Any], cases: list[dict[str, Any]]) -> bool:
    """Retain measured partial progress only inside the existing batch budget."""
    if gate.get("candidate_failure_analysis_status") == "unavailable":
        return False
    behavior = gate.get("candidate_behavior_by_case", {})
    local_repair = any(
        item.get("behavior_check", {}).get("next_action") == "investigate_residuals"
        for item in behavior.values() if isinstance(item, dict)
    )
    if gate.get("status") != "rejected":
        return False
    if gate.get("reason") != "candidate_made_partial_verifier_progress" and not local_repair:
        return False
    if set(gate.get("target_case_ids", [])) != {str(case.get("case_id", "")) for case in cases}:
        return False  # No mixed-Harness evidence for the remaining active cases.
    blocking_evidence_keys = (
        "failed_machine_evidence", "missing_expected_skill_invocations", "missing_expected_tool_invocations",
        "regressed_target_case_ids", "regressed_non_target_case_ids",
    )
    if any(gate.get(key) for key in blocking_evidence_keys):
        return False
    deltas = gate.get("verifier_deltas_by_case", {})
    if not local_repair and (not deltas or not any(delta.get("partial_progress") for delta in deltas.values())):
        return False
    regression_keys = (
        "regressed_requirements", "regressed_fail_to_pass", "regressed_pass_to_pass", "regressed_atomic_checks",
        "regressed_requirement_scores",
    )
    for delta in deltas.values():
        if any(delta.get(key) for key in regression_keys):
            return False
    eval_ref = str(gate.get("candidate_eval_ref_path", ""))
    return bool(
        eval_ref and _eval_ref_complete(Path(eval_ref))
        and set(_eval_case_scores(eval_ref)) == set(gate.get("target_case_ids", []))
        and not _eval_has_errors(eval_ref) and not _skipped_case_ids(eval_ref)
    )


def _candidate_failure_supports_repair(gate: dict[str, Any]) -> bool:
    """Return whether a rejected candidate produced usable repair evidence."""
    if gate.get("candidate_failure_analysis_status") == "unavailable":
        return False
    if str(gate.get("status", "")) != "rejected":
        return False
    if _is_operational_repair(gate) or gate.get("candidate_failure_analysis_ref_path"):
        return True
    return str(gate.get("reason", "")) in {
        "candidate_made_partial_verifier_progress",
        "expected_skill_not_invoked_on_target_case",
        "expected_skill_invoked_after_first_persistent_edit",
        "expected_skill_invoked_outside_activation_window",
        "expected_tool_not_invoked_on_target_case",
        "expected_tool_invoked_after_first_persistent_edit",
        "expected_tool_invoked_outside_activation_window",
    }


def _is_operational_repair(gate: dict[str, Any]) -> bool:
    """Reuse the diagnosed issue only when evidence points to delivery/execution."""
    observations = list(gate.get("candidate_behavior_by_case", {}).values())
    return bool(observations) and all(
        item.get("behavior_check", {}).get("next_action") in {"repair_activation", "repair_execution"}
        for item in observations
    )


def _rejected_capabilities(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return prior rejected actions with evidence for the next plan."""
    return _rejected_capability_history(state["candidate_gates"])


def _candidate_evaluation_output_dir(
    *,
    optimization_output_dir: Path,
    epoch: int,
    batch_index: int,
    attempt_index: int,
    candidate_index: int,
) -> Path:
    """Keep candidate case artifacts below the Windows path-length boundary."""
    return (
        optimization_output_dir.parent
        / "ce"
        / f"e{epoch:03d}"
        / f"b{batch_index:03d}"
        / f"a{attempt_index:03d}"
        / f"c{candidate_index:03d}"
    )
