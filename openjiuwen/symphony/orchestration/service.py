"""Public build, artifact, and online planning service."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal, Mapping, Sequence
from uuid import uuid4

from openjiuwen.core.foundation.llm import Model
from openjiuwen.symphony.models import CapabilityFingerprint, FingerprintArtifact, SourceSnapshot
from openjiuwen.symphony.orchestration.artifacts import (
    SCHEMA_VERSION,
    GraphArtifactStore,
    GraphArtifacts,
    filter_disabled_graph_artifacts,
    is_mixed_graph,
    load_graph_artifacts,
    merge_graph_layers,
    project_graph_layer,
)
from openjiuwen.symphony.config import OrchestrationConfig
from openjiuwen.symphony.orchestration.contracts import (
    CapabilityGraph,
    GraphArtifactStatus,
    GraphBuildResult,
    GraphMutationResult,
    OrchestrationPlan,
    OrchestrationProgress,
    PlanningInput,
)
from openjiuwen.symphony.orchestration.planned_graph import build_planned_graph
from openjiuwen.symphony.orchestration.graph.build import GraphBuildPipeline
from openjiuwen.symphony.orchestration.graph.candidates import CandidateGenerator
from openjiuwen.symphony.orchestration.graph.matcher.cache import (
    CACHE_INDEX_SCHEMA,
    CACHE_RECORD_SCHEMA,
    sanitize_matcher_metadata,
)
from openjiuwen.symphony.orchestration.graph.matcher.ontology import (
    DEFAULT_PROMPT_VERSION,
    EXPERT_PROMPT_VERSION,
    MATCH_SCHEMA_VERSION,
    MATCHER_VERSION,
    OntologyMatcher,
)
from openjiuwen.symphony.orchestration.language import resolve_orchestration_language
from openjiuwen.symphony.orchestration.model import ModelResponseObserver
from openjiuwen.symphony.orchestration.mutation_service import GraphMutationCoordinator
from openjiuwen.symphony.orchestration.mutations import (
    MutationJournal,
    MutationOperation,
    load_inventory,
    load_sync_inventory,
    raise_mutation_error,
)
from openjiuwen.symphony.orchestration.mutations import (
    build_protocol_hash as _build_protocol_hash,
)
from openjiuwen.symphony.orchestration.mutations import (
    capability_identity as _capability_identity,
)
from openjiuwen.symphony.orchestration.mutations import (
    fingerprint_content_hash as _fingerprint_content_hash,
)
from openjiuwen.symphony.orchestration.mutations import (
    run_prepare_artifact as _run_prepare_artifact,
)
from openjiuwen.symphony.orchestration.mutations import (
    stable_sha256 as _stable_sha256,
)
from openjiuwen.symphony.orchestration.planning.beam import BidirectionalBeamPlanner
from openjiuwen.symphony.orchestration.planning.expert_tasks import build_expert_task_plan
from openjiuwen.symphony.orchestration.planning.fast import FastOneShotPlanner
from openjiuwen.symphony.orchestration.routing import (
    ExecutionRoute, PlanningContext, PreparedRoute, RoutingUpgradeRequired,
    eligible_experience_context, inventory_context, route_task,
)
from openjiuwen.symphony.shared.fingerprint import (
    Fingerprint, FingerprintArtifactStore, FingerprintService, coerce_fingerprint,
)
from openjiuwen.symphony.shared.storage import run_artifact_io

if TYPE_CHECKING:
    from openjiuwen.symphony.interfaces.capability import CapabilityProvider
    from openjiuwen.symphony.inventory import DirectoryInventory

ProgressCallback = Callable[[OrchestrationProgress], Any]
PrepareArtifactHook = Callable[[Path], Any]
LOGGER = logging.getLogger(__name__)


class OrchestrationService:
    """Own the capability graph lifecycle and produce online execution plans."""

    def __init__(
        self,
        *,
        graph_artifact_root: str | Path,
        capability_provider: CapabilityProvider
        | Sequence[Any]
        | Callable[[], Sequence[Any] | Awaitable[Sequence[Any]]],
        model: Model | None,
        model_response_observer: ModelResponseObserver | None = None,
        config: OrchestrationConfig | None = None,
        source_snapshot: dict[str, Any] | Callable[[Sequence[Fingerprint]], dict[str, Any]] | None = None,
        prepare_artifact: PrepareArtifactHook | None = None,
        fingerprint_service: FingerprintService | None = None,
        expert_inventory: DirectoryInventory | None = None,
        expert_fingerprint_service: FingerprintService | None = None,
    ) -> None:
        self.graph_artifact_root = Path(graph_artifact_root)
        self.capability_provider = capability_provider
        self.model = model
        self.model_response_observer = model_response_observer
        self.config = config or OrchestrationConfig()
        self.source_snapshot = source_snapshot
        matching = self.config.build.matching
        self.graph_config = {
            "workers": self.config.build.max_concurrency,
            "batch_size": matching.batch_size,
            "require_consensus": matching.require_consensus,
            "max_candidates_per_skill_relation": matching.max_candidates_per_capability_relation,
            "max_port_mappings_per_candidate": matching.max_port_mappings_per_candidate,
            "max_exact_io_pair_fanout": matching.max_exact_io_pair_fanout,
        }
        self.prepare_artifact = prepare_artifact
        self.fingerprint_service = fingerprint_service
        if (expert_inventory is None) != (expert_fingerprint_service is None):
            raise ValueError("Expert graph inventory and fingerprint service must be configured together")
        self.expert_inventory = expert_inventory
        self.expert_fingerprint_service = expert_fingerprint_service
        self._store = GraphArtifactStore(self.graph_artifact_root)
        self._mutation_journal = MutationJournal(self._store)
        self._build_task: asyncio.Task[Any] | None = None
        self._build_id = ""
        self._write_lock = asyncio.Lock()

    @property
    def build_task(self) -> asyncio.Task[Any] | None:
        """Return the task that owns the current build, if one has started."""
        return self._build_task

    def status(self, *, expected_snapshot: dict[str, Any] | None = None) -> GraphArtifactStatus:
        if expected_snapshot is None:
            capabilities = self._sync_capabilities()
            snapshot = self._source_snapshot(capabilities, self._matcher_identity())
        else:
            snapshot = self._merge_build_identity(expected_snapshot, self._matcher_identity())
        status = self._store.status(
            expected_snapshot=snapshot,
            building=self._build_task is not None and not self._build_task.done(),
        )
        return replace(status, build_id=self._build_id or status.build_id)

    def read(self, version: str | None = None) -> CapabilityGraph:
        return CapabilityGraph(self._store.read(version))

    async def build(
        self,
        force: bool = False,
        *,
        progress: ProgressCallback | None = None,
        progress_callback: ProgressCallback | None = None,
        prepare_artifact: PrepareArtifactHook | None = None,
    ) -> GraphBuildResult:
        callback = _resolve_progress_callback(progress, progress_callback)
        progress_dispatcher = _BuildProgressDispatcher(callback)
        current = asyncio.current_task()
        if self._build_task is not None and not self._build_task.done() and self._build_task is not current:
            raise RuntimeError("A Symphony graph build is already running.")
        self._build_task = current
        build_id = uuid4().hex
        self._build_id = build_id
        try:
            async with self._write_lock:
                if self.model is None:
                    raise ValueError("Graph build requires a model for internal ontology matching.")
                expected_version = self._store.current_version()
                progress_dispatcher.start()

                def fingerprint_progress(event, *, layer="skill"):
                    details = {key: value for key, value in event.items() if key != "event"}
                    if layer == "expert":
                        details["layer"] = layer
                    progress_dispatcher.enqueue(str(event.get("event") or "fingerprint.progress"), **details)

                capabilities, provider_snapshot, fingerprint_artifact = await self._load_inventory(
                    force_fingerprint=force, progress=fingerprint_progress,
                )
                matcher = self._create_matcher(capabilities, force=force)
                snapshot = self._source_snapshot(
                    capabilities,
                    matcher.identity_metadata(),
                    provider_snapshot=provider_snapshot,
                )
                expert_artifact = None
                expert_service = self.expert_fingerprint_service
                if expert_service is not None:
                    await run_artifact_io(self.expert_inventory.storage.check, write=True)
                    expert_artifact = await expert_service.build(
                        force=force, progress_callback=lambda event: fingerprint_progress(event, layer="expert"),
                    )
                    snapshot["expert_layer"] = self.expert_layer_snapshot(expert_artifact.source_snapshot)
                if not force:
                    try:
                        existing = self._store.read()
                        if existing.get("source_snapshot") == snapshot:
                            status = self._store.status()
                            await progress_dispatcher.emit("build_reused", version=status.version)
                            await progress_dispatcher.close()
                            return GraphBuildResult(
                                version=str(status.version),
                                graph_path=self.graph_artifact_root / "versions" / str(status.version) / "graph.json",
                                generated_at=str(status.generated_at),
                                build_id=build_id,
                                counts={
                                    "graph_reused_count": 1,
                                    "relation_reused_count": 0,
                                    "relation_resolved_count": 0,
                                },
                            )
                    except FileNotFoundError:
                        pass
                progress_dispatcher.start()
                expert_count = len(expert_artifact.fingerprints) if expert_artifact is not None else 0
                await progress_dispatcher.emit("build_started", capability_count=len(capabilities) + expert_count)
                payload, _diagnostics = await self._construct_graph_payload(
                    capabilities,
                    matcher=matcher,
                    snapshot=snapshot,
                    provider_snapshot=provider_snapshot,
                    progress_dispatcher=progress_dispatcher,
                )
                if expert_artifact is not None:
                    expert_capabilities = [coerce_fingerprint(item) for item in expert_artifact.fingerprints]
                    expert_payload, _ = await self._construct_graph_payload(
                        expert_capabilities,
                        matcher=self._create_matcher(expert_capabilities, force=force, layer="expert"),
                        snapshot=snapshot,
                        provider_snapshot=expert_artifact.source_snapshot,
                        progress_dispatcher=progress_dispatcher,
                        layer="expert",
                    )
                    payload = merge_graph_layers(payload, expert_payload)
                    if fingerprint_artifact is not None:
                        fingerprints = (*fingerprint_artifact.fingerprints, *expert_artifact.fingerprints)
                        digest = _stable_sha256(snapshot)
                        fingerprint_artifact = FingerprintArtifact(
                            source_snapshot=SourceSnapshot(
                                snapshot_id=digest, content_hash=digest, source="symphony-graph",
                                capability_count=len(fingerprints),
                            ),
                            fingerprints=fingerprints,
                        )
                version = _version_id(str(payload["generated_at"]), snapshot)
                payload["build_id"] = build_id
                staged = await run_artifact_io(self._store.stage, payload, version=version)
                if fingerprint_artifact is not None:
                    fingerprint_store = FingerprintArtifactStore(staged.graph_path.parent)
                    await run_artifact_io(fingerprint_store.publish, fingerprint_artifact)
                artifact_hook = prepare_artifact if prepare_artifact is not None else self.prepare_artifact
                await _run_prepare_artifact(artifact_hook, staged.graph_path.parent)
                await self._verify_inventory(provider_snapshot)
                await self._verify_expert_layer(snapshot.get("expert_layer"))
                await asyncio.sleep(0)
                if current is not None and current.cancelling():
                    raise asyncio.CancelledError
                published = self._store.activate_if_current(staged, expected_version=expected_version)
                try:
                    await progress_dispatcher.emit("build_published", version=version)
                    await progress_dispatcher.close()
                except asyncio.CancelledError:
                    await progress_dispatcher.close()
                return replace(published, build_id=build_id)
        except asyncio.CancelledError:
            await progress_dispatcher.cancel()
            await progress_dispatcher.deliver("build_cancelled")
            raise
        except Exception as exc:
            await progress_dispatcher.drain()
            await progress_dispatcher.emit("build_failed", error=str(exc))
            await progress_dispatcher.close()
            raise
        finally:
            await progress_dispatcher.cancel()
            if self._build_task is current:
                self._build_task = None

    async def apply_skill_graph_mutation(
        self,
        operation: MutationOperation,
        changed_skill_ids: Sequence[str],
        *,
        request_id: str,
        source_revision: str,
    ) -> GraphMutationResult:
        """Apply the low-level mutation requested through ``SymphonyGraphEngine``."""

        coordinator = GraphMutationCoordinator(
            store=self._store,
            journal=self._mutation_journal,
            write_lock=self._write_lock,
            model_available=self.model is not None,
            inventory_loader=self._load_mutation_inventory,
            matcher_factory=self._create_matcher,
            snapshot_factory=self._source_snapshot,
            graph_builder=self._construct_mutation_payload,
            prepare_artifact=self.prepare_artifact,
            snapshot_validator=self._verify_inventory,
            expert_layer_validator=self._verify_mutation_expert_layer,
        )
        return await coordinator.mutate(
            operation,
            changed_skill_ids,
            request_id=request_id,
            source_revision=source_revision,
        )

    async def cancel_build(self) -> GraphArtifactStatus:
        task = self._build_task
        if task is not None and not task.done():
            task.cancel()
        return self._store.status(building=task is not None and not task.done())

    async def plan(
        self,
        query: str,
        candidate_ids: Sequence[str] | None = None,
        *,
        # Keep the published planning keyword used by SDK callers.
        type: Literal["auto", "skill", "expert"] = "auto",  # pylint: disable=redefined-builtin
        expert_manifest_paths: Sequence[Path] | None = None,
        language: str = "cn",
        progress: ProgressCallback | None = None,
        disabled_capability_ids: Sequence[str] | None = None,
        dynamic_overlay: dict[str, Any] | None = None,
        graph_revision: str | None = None,
        graph_snapshot: dict[str, Any] | None = None,
        task_cluster_id: str | None = None,
        progress_callback: ProgressCallback | None = None,
        mode: str | None = None,
        inputs: Sequence[PlanningInput | Mapping[str, Any]] = (),
        context: PlanningContext | Mapping[str, Any] | None = None,
        defer_planning: bool = False,
        prepared_route: PreparedRoute | None = None,
        _prepare_context: Callable[[ExecutionRoute], Awaitable[dict[str, Any]]] | None = None,
    ) -> OrchestrationPlan:
        """Dispatch Skill workflows and expert task graphs through one public entrypoint."""
        if type not in {"auto", "skill", "expert"}:
            raise ValueError(f"Unsupported orchestration type: {type}")
        if type != "auto" and (defer_planning or prepared_route is not None):
            raise ValueError("Deferred routing requires type=auto")
        if prepared_route is not None and not isinstance(prepared_route, PreparedRoute):
            raise ValueError("prepared_route must be a PreparedRoute from a deferred plan")
        callback = _resolve_progress_callback(progress, progress_callback)
        if type == "auto":
            graph_options = (dynamic_overlay, graph_revision, graph_snapshot, task_cluster_id)
            if any(value is not None for value in graph_options):
                raise ValueError("Explicit Skill graph options require type=skill.")
            return await self._plan_automatic(
                query, context=context, inputs=inputs, language=resolve_orchestration_language(language),
                mode=mode, progress=callback,
                expert_manifest_paths=expert_manifest_paths, disabled_capability_ids=disabled_capability_ids,
                prepare_context=_prepare_context,
                candidate_ids=candidate_ids,
                defer_planning=defer_planning, prepared_route=prepared_route,
            )
        if type == "expert":
            skill_graph_context = (dynamic_overlay, graph_revision, graph_snapshot, task_cluster_id)
            if disabled_capability_ids or any(value is not None for value in skill_graph_context):
                raise ValueError("Skill graph options cannot be used with type=expert.")
            return await self.plan_subagent_graph(
                query,
                candidate_ids,
                expert_manifest_paths=expert_manifest_paths,
                language=language,
                progress=callback,
                mode=mode,
                inputs=inputs,
            )
        return await self.plan_skill_graph(
            query,
            candidate_ids,
            language=language,
            progress=callback,
            disabled_capability_ids=disabled_capability_ids,
            dynamic_overlay=dynamic_overlay,
            graph_revision=graph_revision,
            graph_snapshot=graph_snapshot,
            task_cluster_id=task_cluster_id,
            mode=mode,
            inputs=inputs,
        )

    async def _plan_automatic(
        self, query: str, *, context: PlanningContext | Mapping[str, Any] | None,
        inputs: Sequence[PlanningInput | Mapping[str, Any]], language: str, mode: str | None,
        progress: ProgressCallback | None, expert_manifest_paths: Sequence[Path] | None,
        disabled_capability_ids: Sequence[str] | None,
        prepare_context: Callable[[ExecutionRoute], Awaitable[dict[str, Any]]] | None,
        candidate_ids: Sequence[str] | None,
        defer_planning: bool, prepared_route: PreparedRoute | None,
    ) -> OrchestrationPlan:
        if not query.strip():
            raise ValueError("query is required")
        if mode is not None and mode not in {"fast", "beam"}:
            raise ValueError(f"Unsupported orchestration mode: {mode}")
        planning_inputs = PlanningInput.validate_many(inputs)
        view = (await inventory_context(self.capability_provider, self.expert_inventory)
                if context is None else PlanningContext.model_validate(context))
        disabled = set(disabled_capability_ids or ())
        view = view.model_copy(update={"skills": [item for item in view.skills if item.id not in disabled]})
        if expert_manifest_paths is not None:
            visible_experts = set()
            if self.expert_inventory is not None:
                paths = {Path(path).resolve() for path in expert_manifest_paths}
                scan = await asyncio.to_thread(self.expert_inventory.experts, allow_partial=True, manifest_paths=paths)
                visible_experts = {item.capability_id for item in scan.capabilities}
            view = view.model_copy(update={"experts": [item for item in view.experts if item.id in visible_experts]})
        if not view.allow_experts:
            view = view.model_copy(update={"experts": []})
        candidates = set(candidate_ids) if candidate_ids is not None else None
        view = eligible_experience_context(view, candidates, disabled)
        if candidates is not None:
            view = view.model_copy(update={
                kind: [item for item in getattr(view, kind) if item.id in candidates]
                for kind in ("skills", "experts", "tools")
            })
        for kind in ("skill", "expert"):
            required = set(getattr(view, f"required_{kind}_ids"))
            if not required.issubset(item.id for item in getattr(view, f"{kind}s")):
                raise ValueError(f"A required {kind} is unavailable among the eligible candidates")
        graph_inputs = planning_inputs
        if view.required_skill_ids or view.required_expert_ids:
            names = {item.name for item in planning_inputs}
            name = "required_capabilities"
            while name in names:
                name = f"_{name}"
            graph_inputs = (*planning_inputs, PlanningInput(name=name, kind="text", value=json.dumps({
                "required_skill_ids": view.required_skill_ids, "required_expert_ids": view.required_expert_ids,
            }, ensure_ascii=False)))
        feedback = ""
        resumed = prepared_route.resolve(query, view, planning_inputs) if prepared_route is not None else None
        if resumed is not None and prepared_route is not None:
            used = max(view.reconsiderations, prepared_route.reconsiderations)
            view = view.model_copy(update={"reconsiderations": used})
        for attempt in range(2 - view.reconsiderations):
            if resumed is not None and not attempt:
                route = resumed
                await _emit(progress, "route_reused", execution_route=route.model_dump(exclude_none=True))
            else:
                await _emit(progress, "route_started", request_id=view.request_id)
                route = await route_task(
                    query, model=self.model, context=view, inputs=planning_inputs,
                    observer=self.model_response_observer, feedback=feedback,
                    language=language,
                )
                await _emit(progress, "route_completed", execution_route=route.model_dump(exclude_none=True))
            summary = route.model_dump(exclude_none=True)
            summary["reconsiderations"] = view.reconsiderations + attempt
            if defer_planning or not route.requires_planning:
                snapshot = None
                if defer_planning and view.request_id and route.strategy != "compose_experience":
                    snapshot = PreparedRoute.capture(query, view, route, planning_inputs)
                return OrchestrationPlan({"execution_route": summary}, prepared_route=snapshot)
            options = await prepare_context(route) if prepare_context is not None else {}
            skill_workflow = route.strategy == "capability_workflow"
            try:
                if skill_workflow:
                    planned = await self.plan_skill_graph(
                        query, route.skill_ids, language=language, mode=mode, progress=progress,
                        inputs=graph_inputs, disabled_capability_ids=disabled_capability_ids,
                        visible_capability_ids=[item.id for item in view.skills],
                        dynamic_overlay=options.get("dynamic_overlay"), graph_revision=options.get("graph_revision"),
                        graph_snapshot=options.get("graph_snapshot"), task_cluster_id=options.get("task_cluster_id"),
                    )
                else:
                    planned = await self.plan_subagent_graph(
                        query, route.expert_ids or None, language=language, mode=mode, progress=progress,
                        inputs=graph_inputs, expert_manifest_paths=expert_manifest_paths,
                        visible_capability_ids=[item.id for item in view.experts],
                        max_tasks=1 if route.strategy == "single_expert" else None,
                    )
            except RoutingUpgradeRequired as exc:
                if attempt or view.reconsiderations:
                    raise ValueError("Routing could not resolve an executable strategy") from exc
                feedback = str(exc)
                await _emit(progress, "route_reconsidered", reason=feedback)
                continue
            graph = planned["planned_graph"]["graph"]
            if graph["metadata"]["status"] == "no_plan" and not attempt and not view.reconsiderations:
                feedback = graph["metadata"].get("reason") or "The selected capabilities did not produce a viable plan"
                await _emit(progress, "route_reconsidered", reason=feedback)
                continue
            if graph["metadata"]["status"] == "ready":
                expert_ids = {node["metadata"].get("expert_id") for node in graph["nodes"].values()}
                if not set(view.required_expert_ids).issubset(expert_ids):
                    raise ValueError("Planned graph omits a required installed expert")
                if skill_workflow and not set(view.required_skill_ids).issubset(graph["nodes"]):
                    raise ValueError("Planned graph omits a required Skill")
                if skill_workflow:
                    summary["skill_ids"] = list(graph["nodes"])
            if graph["metadata"]["status"] == "ready" and len(graph["nodes"]) == 1:
                summary["initial_strategy"] = route.strategy
                summary["strategy"] = "single_capability" if skill_workflow else "single_expert"
                if skill_workflow:
                    summary["requires_planning"] = False
                    summary["skill_ids"] = list(graph["nodes"])
            return OrchestrationPlan({
                **planned, "execution_route": summary,
                "planning_inputs": [item.model_dump(exclude_none=True) for item in graph_inputs],
            })
        raise ValueError("Symphony routing did not produce an executable strategy")

    async def plan_skill_graph(
        self,
        query: str,
        candidate_ids: Sequence[str] | None = None,
        *,
        language: str = "cn",
        progress: ProgressCallback | None = None,
        disabled_capability_ids: Sequence[str] | None = None,
        dynamic_overlay: dict[str, Any] | None = None,
        graph_revision: str | None = None,
        graph_snapshot: dict[str, Any] | None = None,
        task_cluster_id: str | None = None,
        progress_callback: ProgressCallback | None = None,
        mode: str | None = None,
        inputs: Sequence[PlanningInput | Mapping[str, Any]] = (),
        visible_capability_ids: Sequence[str] | None = None,
    ) -> OrchestrationPlan:
        """Plan a Skill workflow using the published Skill graph."""
        callback = _resolve_progress_callback(progress, progress_callback)
        if self.model is None:
            raise ValueError("Symphony planning requires a model.")
        planning_inputs = PlanningInput.validate_many(inputs)
        await _emit(callback, "plan_started", query=query)
        artifacts = load_graph_artifacts(self.graph_artifact_root, graph_revision, kind="skill")
        artifacts = filter_disabled_graph_artifacts(
            artifacts,
            disabled_capability_ids,
            visible_capability_ids=visible_capability_ids,
        )
        planning_mode = mode or self.config.plan.mode
        if planning_mode not in {"fast", "beam"}:
            raise ValueError(f"Unsupported orchestration mode: {planning_mode}")
        normalized_language = resolve_orchestration_language(language)
        selected, _summary = _input_candidate_summary(candidate_ids, artifacts.skills)
        empty_shortlist = candidate_ids is not None and not selected
        if empty_shortlist:
            plan_id = str(uuid4())
            planned_graph = build_planned_graph(
                {"plan_id": plan_id, "status": "no_plan", "plans": []}, artifacts, layer="skill",
            )
            if graph_snapshot is not None:
                planned_graph["graph_snapshot"] = dict(graph_snapshot)
            await _emit(callback, "plan_completed", plan_id=plan_id)
            return OrchestrationPlan({"planned_graph": planned_graph})
        effective_overlay = dynamic_overlay if self.config.plan.dynamic_graph_enabled else {}
        planner: Any
        if planning_mode == "beam":
            planner = BidirectionalBeamPlanner(
                artifacts,
                model=self.model,
                model_response_observer=self.model_response_observer,
                min_edge_confidence=self.config.min_edge_confidence,
                top_k=self.config.plan.top_k,
                max_depth=self.config.plan.max_depth,
                candidate_skill_ids=selected,
                progress_callback=_planner_progress_callback(callback),
                language=normalized_language,
                dynamic_overlay=effective_overlay,
                task_cluster_id=task_cluster_id,
                layer="skill",
                inputs=planning_inputs,
            )
        else:
            planner = FastOneShotPlanner(
                artifacts,
                model=self.model,
                model_response_observer=self.model_response_observer,
                min_edge_confidence=self.config.min_edge_confidence,
                max_depth=self.config.plan.max_depth,
                candidate_skill_ids=selected,
                language=normalized_language,
                dynamic_overlay=effective_overlay,
                task_cluster_id=task_cluster_id,
                layer="skill",
                inputs=planning_inputs,
            )
        result = await planner.plan(query)
        if result.get("success") is False:
            detail = str(result.get("detail") or "Symphony planner failed to produce a valid plan.").strip()
            raise ValueError(f"Symphony planning failed: {detail}")
        result["plan_id"] = str(uuid4())
        planned_graph = build_planned_graph(result, artifacts, layer="skill")
        if graph_snapshot is not None:
            planned_graph["graph_snapshot"] = dict(graph_snapshot)
        public_result = OrchestrationPlan({"planned_graph": planned_graph})
        await _emit(callback, "plan_completed", plan_id=result["plan_id"])
        return public_result

    async def plan_subagent_graph(
        self,
        query: str,
        candidate_ids: Sequence[str] | None = None,
        *,
        expert_manifest_paths: Sequence[Path] | None = None,
        language: str = "cn",
        progress: ProgressCallback | None = None,
        mode: str | None = None,
        inputs: Sequence[PlanningInput | Mapping[str, Any]] = (),
        visible_capability_ids: Sequence[str] | None = None,
        max_tasks: int | None = None,
    ) -> OrchestrationPlan:
        """Plan task instances for visible installed experts and inline roles."""
        if not query.strip():
            raise ValueError("query is required")
        if self.model is None:
            raise ValueError("Symphony planning requires a model.")
        planning_mode = mode or self.config.plan.mode
        if planning_mode not in {"fast", "beam"}:
            raise ValueError(f"Unsupported orchestration mode: {planning_mode}")
        planning_inputs = PlanningInput.validate_many(inputs)
        await _emit(progress, "plan_started", query=query)
        artifacts = await asyncio.to_thread(self._load_expert_task_artifacts, expert_manifest_paths)
        if visible_capability_ids is not None:
            artifacts = filter_disabled_graph_artifacts(artifacts, None, visible_capability_ids=visible_capability_ids)
        planned_graph = await build_expert_task_plan(
            query,
            artifacts,
            model=self.model,
            config=self.config,
            mode=planning_mode,
            language=resolve_orchestration_language(language),
            candidate_ids=candidate_ids,
            model_response_observer=self.model_response_observer,
            inputs=planning_inputs,
            max_tasks=max_tasks,
        )
        await _emit(progress, "plan_completed", plan_id=planned_graph["graph"]["id"])
        return OrchestrationPlan({"planned_graph": planned_graph})

    def _load_expert_task_artifacts(self, manifest_paths: Sequence[Path] | None) -> GraphArtifacts:
        if self.expert_inventory is not None:
            try:
                artifacts = load_graph_artifacts(self.graph_artifact_root, kind="expert")
            except FileNotFoundError:
                pass
            else:
                return filter_disabled_graph_artifacts(
                    artifacts, None, visible_capability_ids=self._visible_expert_ids(artifacts, manifest_paths),
                )
        return GraphArtifacts(self.graph_artifact_root, {}, [], {}, {})

    def _visible_expert_ids(self, artifacts: GraphArtifacts, manifest_paths: Sequence[Path] | None) -> set[str]:
        paths = None
        if manifest_paths is not None:
            paths = set()
            for path in manifest_paths:
                try:
                    paths.add(Path(path).resolve(strict=True))
                except (OSError, RuntimeError):
                    continue
        live = self.expert_inventory.experts(allow_partial=True, manifest_paths=paths).content_hashes
        return {
            item["id"]
            for item in artifacts.skills
            if item["id"] in live and live[item["id"]] == item.get("content_hash")
        }

    async def _construct_graph_payload(
        self,
        capabilities: Sequence[Fingerprint],
        *,
        matcher: OntologyMatcher,
        snapshot: dict[str, Any],
        provider_snapshot: SourceSnapshot | None,
        progress_dispatcher: _BuildProgressDispatcher | None = None,
        layer: str = "skill",
    ) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
        def graph_progress(stage: str, **details: Any) -> None:
            if progress_dispatcher is not None:
                if layer == "expert":
                    details["layer"] = layer
                progress_dispatcher.enqueue(stage, **details)

        def matcher_progress(event: str, current: int, total: int, details: dict[str, Any]) -> None:
            candidate_progress = {}
            for key in (
                "completed_candidate_count",
                "total_candidate_count",
                "reused_candidate_count",
            ):
                if key in details:
                    candidate_progress[key] = details[key]
            graph_progress(
                "graph.resolve.progress",
                matcher_event=event,
                current=current,
                total=total,
                details=details,
                **candidate_progress,
            )

        matcher.progress = matcher_progress
        candidate_generator = CandidateGenerator(
            max_candidates_per_skill_relation=matcher.graph_config["max_candidates_per_skill_relation"],
            max_port_mappings_per_candidate=matcher.graph_config["max_port_mappings_per_candidate"],
            max_exact_io_pair_fanout=matcher.graph_config["max_exact_io_pair_fanout"],
        )
        build_result = await GraphBuildPipeline(
            resolver=matcher,
            candidate_generator=candidate_generator,
            layer=layer,
        ).build(
            capabilities,
            progress=graph_progress,
        )
        if progress_dispatcher is not None:
            await progress_dispatcher.drain()
        diagnostics = tuple(item.to_dict() for item in build_result.diagnostics)
        generated_at = datetime.now(timezone.utc).isoformat()
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": generated_at,
            "source_snapshot": snapshot,
            "capabilities": [item.to_dict() for item in build_result.skills],
            "nodes": [item.to_dict() for item in build_result.graph.nodes],
            "edges": [item.to_dict() for item in build_result.graph.edges],
            "lookup": build_result.lookup.to_dict(),
            "diagnostics": list(diagnostics),
            "capability_hashes": {
                _capability_identity(item.type, item.id): _fingerprint_content_hash(item) for item in capabilities
            },
            "graph_identity_hashes": {
                _capability_identity(item.type, item.id): _stable_sha256(item.graph_identity_dict())
                for item in capabilities
            },
            "build_protocol_hash": _build_protocol_hash(snapshot),
            "config": {
                "orchestration": self.config.model_dump(mode="json"),
                "graph": matcher.graph_config,
                "thresholds": build_result.manifest.thresholds,
                "candidate_generation": build_result.manifest.candidate_generation,
                "llm": build_result.manifest.llm,
            },
        }
        if provider_snapshot is not None:
            payload["provider_source_snapshot"] = provider_snapshot.model_dump(mode="json", exclude_none=True)
        return payload, diagnostics

    async def _construct_mutation_payload(
        self,
        capabilities: Sequence[Fingerprint],
        *,
        matcher: OntologyMatcher,
        snapshot: dict[str, Any],
        provider_snapshot: SourceSnapshot,
        current_payload: dict[str, Any],
    ) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
        payload, diagnostics = await self._construct_graph_payload(
            capabilities, matcher=matcher, snapshot=snapshot, provider_snapshot=provider_snapshot,
        )
        if is_mixed_graph(current_payload):
            payload["source_snapshot"]["expert_layer"] = current_payload["source_snapshot"]["expert_layer"]
            payload = merge_graph_layers(payload, project_graph_layer(current_payload, "expert"))
        return payload, diagnostics

    def expert_layer_snapshot(self, snapshot: SourceSnapshot) -> dict[str, Any]:
        return {
            "protocol": "expert-graph-v1",
            "match_prompt": EXPERT_PROMPT_VERSION,
            "roots": [str(source.root) for source in self.expert_inventory.sources("expert")],
            "inventory": snapshot.model_dump(mode="json", exclude_none=True),
        }

    async def _verify_expert_layer(self, expected: dict[str, Any] | None) -> None:
        latest = None
        if self.expert_inventory is not None:
            scan = await run_artifact_io(self.expert_inventory.scan)
            latest = self.expert_layer_snapshot(scan.source_snapshot)
        if latest != expected:
            raise RuntimeError("Expert inventory changed; previous graph version preserved")

    async def _verify_mutation_expert_layer(self, expected: dict[str, Any] | None) -> None:
        try:
            await self._verify_expert_layer(expected)
        except (ValueError, RuntimeError) as exc:
            raise_mutation_error(
                "full_rebuild_required", "Expert inventory changed; refresh the graph before applying Skill mutations",
                cause=exc,
            )

    async def _load_inventory(
        self,
        *,
        require_atomic: bool = False,
        force_fingerprint: bool = False,
        progress: ProgressCallback | None = None,
    ) -> tuple[list[Fingerprint], SourceSnapshot | None, FingerprintArtifact | None]:
        if self.fingerprint_service is not None:
            artifact = await self.fingerprint_service.build(force=force_fingerprint, progress_callback=progress)
            return (
                [coerce_fingerprint(item) for item in artifact.fingerprints],
                artifact.source_snapshot,
                artifact,
            )
        capabilities, snapshot, _ = await load_inventory(
            self.capability_provider,
            require_atomic=require_atomic,
            current_version=self._store.current_version(),
        )
        return capabilities, snapshot, None

    async def _load_mutation_inventory(
        self,
    ) -> tuple[list[Fingerprint], SourceSnapshot | None, list[CapabilityFingerprint] | None]:
        if self.fingerprint_service is None:
            return await load_inventory(
                self.capability_provider, require_atomic=True, current_version=self._store.current_version(),
            )
        capabilities, snapshot, artifact = await self._load_inventory(require_atomic=True)
        return capabilities, snapshot, list(artifact.fingerprints) if artifact is not None else None

    async def _verify_inventory(self, expected: SourceSnapshot | None) -> None:
        if expected is None:
            return
        atomic_reader = getattr(self.capability_provider, "inventory_snapshot", None)
        snapshot_reader = getattr(self.capability_provider, "source_snapshot", None)
        if callable(atomic_reader):
            result = atomic_reader()
            if inspect.isawaitable(result):
                result = await result
            latest = result[0]
        elif callable(snapshot_reader):
            latest = snapshot_reader()
            if inspect.isawaitable(latest):
                latest = await latest
        else:
            return
        if latest != expected:
            raise RuntimeError("Capability inventory changed during the graph build; previous version preserved")

    def _sync_capabilities(self) -> list[Fingerprint]:
        return load_sync_inventory(self.capability_provider)

    def _source_snapshot(
        self,
        capabilities: Sequence[Fingerprint],
        matcher_identity: dict[str, Any],
        *,
        provider_snapshot: SourceSnapshot | None = None,
    ) -> dict[str, Any]:
        if provider_snapshot is not None:
            supplemental: dict[str, Any] = {}
            if callable(self.source_snapshot):
                supplemental = dict(self.source_snapshot(capabilities))
            elif isinstance(self.source_snapshot, dict):
                supplemental = dict(self.source_snapshot)
            base = {
                **supplemental,
                **provider_snapshot.model_dump(mode="json", exclude_none=True),
            }
        elif callable(self.source_snapshot):
            base = dict(self.source_snapshot(capabilities))
        elif isinstance(self.source_snapshot, dict):
            base = dict(self.source_snapshot)
        else:
            canonical = json.dumps(
                [item.to_internal_dict() for item in sorted(capabilities, key=lambda item: item.id)],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            base = {
                "capability_count": len(capabilities),
                "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            }
        return self._merge_build_identity(base, matcher_identity)

    def _merge_build_identity(
        self,
        snapshot: dict[str, Any],
        matcher_identity: dict[str, Any],
    ) -> dict[str, Any]:
        normalized_graph_config = _normalized_graph_config(self.graph_config)
        candidate_generation = {
            "max_candidates_per_skill_relation": normalized_graph_config.get("max_candidates_per_skill_relation"),
            "max_port_mappings_per_candidate": normalized_graph_config.get("max_port_mappings_per_candidate"),
            "max_exact_io_pair_fanout": normalized_graph_config.get("max_exact_io_pair_fanout"),
        }
        return sanitize_matcher_metadata(
            {
                **snapshot,
                "symphony_graph_build": {
                    "matcher": matcher_identity,
                    "candidate_generation": candidate_generation,
                },
            }
        )

    def _matcher_identity(self) -> dict[str, Any]:
        if self.model is None:
            current_identity = {
                "matcher_version": MATCHER_VERSION,
                "prompt_version": DEFAULT_PROMPT_VERSION,
                "match_schema_version": MATCH_SCHEMA_VERSION,
                "cache_record_schema_version": CACHE_RECORD_SCHEMA,
                "cache_index_schema_version": CACHE_INDEX_SCHEMA,
                "graph_config": _normalized_graph_config(self.graph_config),
                "batch_size": _positive_graph_int(self.graph_config, "batch_size", 12),
                "max_workers": _graph_workers(self.graph_config),
                "require_consensus": _graph_bool(self.graph_config, "require_consensus", True),
                "consensus_runs": 2 if _graph_bool(self.graph_config, "require_consensus", True) else 1,
                "thresholds": {"can_feed": self.config.min_edge_confidence},
            }
            try:
                source_snapshot = self._store.read().get("source_snapshot", {})
            except FileNotFoundError:
                source_snapshot = {}
            build_identity = source_snapshot.get("symphony_graph_build", {})
            stored_identity = build_identity.get("matcher", {}) if isinstance(build_identity, dict) else {}
            identity = dict(stored_identity) if isinstance(stored_identity, dict) else {}
            identity.update(current_identity)
            identity.setdefault("model", None)
            identity.setdefault("backend", None)
            identity.setdefault("temperature", None)
            return identity
        return self._create_matcher([], force=True).identity_metadata()

    def _create_matcher(
        self, capabilities: Sequence[Fingerprint], *, force: bool, layer: str = "skill",
    ) -> OntologyMatcher:
        if self.model is None:
            raise ValueError("Graph build requires a model for internal ontology matching.")
        normalized_graph_config = _normalized_graph_config(self.graph_config)
        cache_name = "expert_relation_matches.json" if layer == "expert" else "relation_matches.json"
        return OntologyMatcher(
            self.model,
            model_response_observer=self.model_response_observer,
            fingerprints=capabilities,
            cache_path=None if force else self.graph_artifact_root / "cache" / cache_name,
            batch_size=normalized_graph_config["batch_size"],
            max_workers=normalized_graph_config["max_workers"],
            require_consensus=normalized_graph_config["require_consensus"],
            graph_config=normalized_graph_config,
            thresholds={"can_feed": self.config.min_edge_confidence},
            layer=layer,
        )


def _input_candidate_summary(
    values: Sequence[str] | None,
    capabilities: Sequence[dict[str, Any]],
) -> tuple[tuple[str, ...] | None, dict[str, Any]]:
    normalized = tuple(dict.fromkeys(str(item or "").strip() for item in values or [] if str(item or "").strip()))
    known = {str(item.get("id") or "") for item in capabilities}
    by_name: dict[str, list[str]] = {}
    for item in capabilities:
        by_name.setdefault(str(item.get("name") or ""), []).append(str(item.get("id") or ""))
    selected = []
    for value in normalized:
        resolved = value if value in known else ""
        matching_ids = by_name.get(value, [])
        if not resolved and len(matching_ids) == 1:
            resolved = matching_ids[0]
        if resolved and resolved not in selected:
            selected.append(resolved)
    fallback_reason = ""
    if values is None:
        fallback_reason = "candidate_ids not provided"
    elif not normalized:
        fallback_reason = "candidate_ids is empty"
    elif not selected:
        fallback_reason = "candidate_ids did not match current graph"
    return (None if values is None else tuple(selected)), {
        "source": "input",
        "used": bool(selected),
        "candidate_ids": selected,
        "candidate_count": len(selected),
        "fallback_reason": fallback_reason,
    }


def _resolve_progress_callback(
    progress: ProgressCallback | None,
    progress_callback: ProgressCallback | None,
) -> ProgressCallback | None:
    if progress is not None and progress_callback is not None and progress is not progress_callback:
        raise ValueError("Pass either progress or progress_callback, not both.")
    return progress if progress is not None else progress_callback


def _planner_progress_callback(
    callback: ProgressCallback | None,
) -> Callable[[dict[str, Any]], Any] | None:
    if callback is None:
        return None

    def emit(item: dict[str, Any]) -> Any:
        details = {key: value for key, value in item.items() if key != "event"}
        return callback(OrchestrationProgress(str(item.get("event") or "plan_progress"), **details))

    return emit


def _positive_graph_int(config: dict[str, Any], key: str, default: int) -> int:
    raw = config.get(key, default)
    if isinstance(raw, bool):
        raise TypeError(f"graph_config[{key!r}] must be a positive integer.")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"graph_config[{key!r}] must be a positive integer.") from exc
    if value < 1:
        raise ValueError(f"graph_config[{key!r}] must be a positive integer.")
    return value


def _graph_workers(config: dict[str, Any]) -> int:
    key = "max_workers" if "max_workers" in config else "workers"
    return _positive_graph_int(config, key, 1)


def _graph_bool(config: dict[str, Any], key: str, default: bool) -> bool:
    value = config.get(key, default)
    if not isinstance(value, bool):
        raise TypeError(f"graph_config[{key!r}] must be a boolean.")
    return value


def _normalized_graph_config(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "batch_size": _positive_graph_int(config, "batch_size", 12),
        "max_workers": _graph_workers(config),
        "require_consensus": _graph_bool(config, "require_consensus", True),
        "max_candidates_per_skill_relation": _positive_graph_int(config, "max_candidates_per_skill_relation", 32),
        "max_port_mappings_per_candidate": _positive_graph_int(config, "max_port_mappings_per_candidate", 12),
        "max_exact_io_pair_fanout": _positive_graph_int(config, "max_exact_io_pair_fanout", 64),
    }


def _version_id(generated_at: str, snapshot: dict[str, Any]) -> str:
    stamp = generated_at.replace("+00:00", "Z").replace(":", "").replace("-", "").replace(".", "")
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()[:10]
    return f"{stamp}-{digest}"


async def _emit(callback: ProgressCallback | None, event: str, **details: Any) -> None:
    if callback is None:
        return
    result = callback(OrchestrationProgress(event, **details))
    if inspect.isawaitable(result):
        await result


@dataclass
class _QueuedBuildProgress:
    item: OrchestrationProgress
    completion: asyncio.Future[None] | None = None


class _BuildProgressDispatcher:
    """Serialize build progress through one build-scoped worker."""

    def __init__(self, callback: ProgressCallback | None) -> None:
        self.callback = callback
        self._queue: asyncio.Queue[_QueuedBuildProgress | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self.callback is not None and self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="symphony-build-progress")

    def enqueue(self, event: str, **details: Any) -> None:
        if self.callback is not None:
            self._queue.put_nowait(_QueuedBuildProgress(OrchestrationProgress(event, **details)))

    async def drain(self) -> None:
        if self._worker is not None:
            await self._queue.join()

    async def emit(self, event: str, **details: Any) -> None:
        if self._worker is None:
            await self.deliver(event, **details)
            return
        completion = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(
            _QueuedBuildProgress(
                OrchestrationProgress(event, **details),
                completion,
            )
        )
        await completion

    async def close(self) -> None:
        worker = self._worker
        if worker is None:
            return
        if not worker.done():
            self._queue.put_nowait(None)
        await asyncio.gather(worker, return_exceptions=True)
        self._worker = None

    async def cancel(self) -> None:
        worker = self._worker
        if worker is not None:
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            self._worker = None
        while not self._queue.empty():
            queued = self._queue.get_nowait()
            if queued is not None and queued.completion is not None and not queued.completion.done():
                queued.completion.cancel()
            self._queue.task_done()

    async def deliver(self, event: str, **details: Any) -> None:
        await self._deliver(OrchestrationProgress(event, **details))

    async def _run(self) -> None:
        while True:
            queued = await self._queue.get()
            try:
                if queued is None:
                    return
                await self._deliver(queued.item)
                if queued.completion is not None and not queued.completion.done():
                    queued.completion.set_result(None)
            except asyncio.CancelledError:
                if queued is not None and queued.completion is not None and not queued.completion.done():
                    queued.completion.cancel()
                raise
            finally:
                self._queue.task_done()

    async def _deliver(self, item: OrchestrationProgress) -> None:
        if self.callback is None:
            return
        try:
            result = self.callback(item)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            LOGGER.warning("Symphony build progress callback cancelled for event %s", item.event)
        except Exception:
            LOGGER.warning("Symphony build progress callback failed for event %s", item.event, exc_info=True)
