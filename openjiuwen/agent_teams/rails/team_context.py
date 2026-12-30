# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team build-context handles + accessors for team rail providers.

Team rails (``TeamToolRail`` / ``TeamPolicyRail`` / ...) need live runtime
handles — ``team_backend`` / ``workspace_manager`` / ``model_allocator`` / ... —
that the ``AgentConfigurator`` constructs at setup time, not platform-supplied
spec data. Those handles ride on the per-member ``BuildContext.extras`` under
the ``TeamHandleKey`` namespace; team rail provider factories read them directly
(they are runtime plumbing, not serializable construction params — mirroring how
swarm passes runtime-specific handles such as ``_parent_model`` through extras).

``inject_team_handles`` is the single writer (the configurator); the ``get_*``
accessors are the readers (the provider factories). Rails are never cached:
every native rebuild mints a fresh rail through its provider factory. State that
must outlive a rebuild lives in a reused object injected here and passed into the
fresh rail's constructor — e.g. ``reliability_components`` carries the detector
sliding windows and the leader's bound anomaly sink across cycles.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Optional,
)

if TYPE_CHECKING:
    from openjiuwen.agent_teams.experts.bound_group import BoundAgentGroup
    from openjiuwen.agent_teams.experts.catalog import ExpertCatalog
    from openjiuwen.agent_teams.messager import Messager
    from openjiuwen.agent_teams.models.allocator import ModelAllocator
    from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec  # isort: skip
    from openjiuwen.agent_teams.reliability.factory import ReliabilityComponents
    from openjiuwen.agent_teams.reliability.pending_rail import PendingReliabilityPlan
    from openjiuwen.agent_teams.team_context import TaskOutcomeTracker, TaskRevisionTracker
    from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager
    from openjiuwen.agent_teams.tools.team import TeamBackend
    from openjiuwen.harness.tools.worktree import WorktreeManager


@dataclass(frozen=True)
class ExpertBinding:
    """Team-spec data the leader's ``spawn_expert`` works with.

    Attributes:
        bound_group: The AgentGroup the team was assembled from, if any.
        persona_workspace: Workspace root substituted for ``{{ workspace }}``
            when a template persona is rendered (the ``teammate`` base spec's).
    """

    bound_group: Optional["BoundAgentGroup"] = None
    restrict_to_bound_group: bool = False
    """Only templates from the bound AgentGroup may be spawned when enabled by the host."""
    persona_workspace: Optional[str] = None
    persona_language: Optional[str] = None
    """Language personas render in: the base spec's own, as ``compose_template_member`` uses."""


class TeamHandleKey:
    """extras keys under which team live handles ride on the build context."""

    EXTENSION_BUS = "team.extension_bus"
    TEAM_BACKEND = "team.team_backend"
    WORKSPACE_MANAGER = "team.workspace_manager"
    MODEL_ALLOCATOR = "team.model_allocator"
    MESSAGER = "team.messager"
    SWARMFLOW_MODEL_RESOLVER = "team.swarmflow_model_resolver"
    SWARMFLOW_WORKER_BASE_SPEC = "team.swarmflow_worker_base_spec"
    SWARMFLOW_HUMAN_BASE_SPEC = "team.swarmflow_human_base_spec"
    SWARMFLOW_CONCURRENCY_GOVERNOR = "team.swarmflow_concurrency_governor"
    SWARMFLOW_BUDGET = "team.swarmflow_budget"
    RELIABILITY_COMPONENTS = "team.reliability_components"
    RELIABILITY_PENDING = "team.reliability_pending"
    PERMISSIONS_OVERRIDE = "team.permissions_override"
    WORKTREE_MANAGER = "team.worktree_manager"
    SWARMFLOW_EXTERNAL_CLI_AGENTS = "team.swarmflow_external_cli_agents"
    SWARMFLOW_EXPERT_SPECS = "team.swarmflow_expert_specs"
    SWARMFLOW_GROUP = "team.swarmflow_group"
    EXPERT_CATALOG = "team.expert_catalog"
    EXPERT_BINDING = "team.expert_binding"
    TASK_EVENT_TRACKER = "team.task_event_tracker"


def inject_team_handles(
    extras: dict[str, Any],
    *,
    team_backend: Optional["TeamBackend"] = None,
    workspace_manager: Optional["TeamWorkspaceManager"] = None,
    model_allocator: Optional["ModelAllocator"] = None,
    messager: Optional["Messager"] = None,
    swarmflow_model_resolver: Optional[Callable[[str], Any]] = None,
    swarmflow_worker_base_spec: Optional["DeepAgentSpec"] = None,
    swarmflow_human_base_spec: Optional["DeepAgentSpec"] = None,
    swarmflow_concurrency_governor: Any = None,
    swarmflow_budget: Any = None,
    reliability_components: Optional["ReliabilityComponents"] = None,
    reliability_pending: Optional["PendingReliabilityPlan"] = None,
    permissions_override: Optional[dict[str, str]] = None,
    worktree_manager: Optional["WorktreeManager"] = None,
    swarmflow_external_cli_agents: tuple[Any, ...] = (),
    swarmflow_expert_specs: Optional[dict[str, Any]] = None,
    swarmflow_group: str | None = None,
    expert_catalog: Optional["ExpertCatalog"] = None,
    expert_binding: Optional["ExpertBinding"] = None,
    task_event_tracker: "TaskOutcomeTracker | TaskRevisionTracker | None" = None,
) -> None:
    """Write the team live handles into ``extras`` (configurator-side).

    The caller must hand a per-member extras dict (decoupled from any shared
    base context) so members never cross-contaminate handles or caches.

    Args:
        extras: The per-member ``BuildContext.extras`` dict to populate.
        team_backend: The member's team backend.
        workspace_manager: The team workspace manager, if any.
        model_allocator: The team model allocator, if any.
        messager: The member's messager, if any.
        swarmflow_model_resolver: The leader's swarmflow worker-model resolver, if
            any (non-None only for a leader with ``enable_swarmflow``).
        swarmflow_worker_base_spec: The base ``DeepAgentSpec`` swarmflow workers
            derive from (the team's teammate spec, or the leader spec when no
            teammate is configured). Non-None only for a swarmflow leader; carries
            teammate capabilities (model / tools / skills / workspace) WITHOUT the
            team rails, so each worker is a teammate-equivalent without team tools.
        swarmflow_budget: The leader's shared ``BudgetLedger``, capping the tokens
            all its swarmflow runs may burn. Non-None only for a swarmflow leader;
            unbounded (``total=None``) unless ``swarmflow_budget`` is configured.
        reliability_components: The member's reused reliability core (detectors /
            remediator / local reporter), if reliability is enabled. Built once
            and wrapped by a fresh rail each cycle so its state outlives rebuilds.
        reliability_pending: The deferred build plan handed to the rail factory
            when a host extension bus is wired — the factory then produces a
            ``PendingReliabilityRail`` that completes the plan on first invoke.
        permissions_override: Per-member permission narrowing from
            ``spawn_teammate.permissions``.  ``None`` when no override was
            specified at spawn time.
        worktree_manager: The owner-scoped worktree manager, if worktree
            isolation is enabled for this team.
        swarmflow_external_cli_agents: Declared external CLI agent entries for
            this team's swarmflow runs; empty when none are configured.
        swarmflow_expert_specs: AgentGroup members a swarmflow script may pick via
            ``agent_template`` (member name → expert entry). Empty / None when the
            session has no AgentGroup bound.
        expert_catalog: The host's expert locating protocol. Leader-only; None
            keeps ``view_experts`` / ``view_expert_groups`` / ``spawn_expert``
            unregistered.
        expert_binding: What ``spawn_expert`` needs from the team spec (bound
            AgentGroup, persona workspace). Set together with ``expert_catalog``.
        task_event_tracker: The member's next-input task notice tracker
            (F_119 / F_129), owned by its TeamAgent. Each rebuilt policy rail
            borrows it, so its in-memory baseline outlives rebuilds and is the
            same one the coordination handler claims through.
    """
    extras[TeamHandleKey.TEAM_BACKEND] = team_backend
    extras[TeamHandleKey.WORKSPACE_MANAGER] = workspace_manager
    extras[TeamHandleKey.MODEL_ALLOCATOR] = model_allocator
    extras[TeamHandleKey.MESSAGER] = messager
    extras[TeamHandleKey.SWARMFLOW_MODEL_RESOLVER] = swarmflow_model_resolver
    extras[TeamHandleKey.SWARMFLOW_WORKER_BASE_SPEC] = swarmflow_worker_base_spec
    extras[TeamHandleKey.SWARMFLOW_HUMAN_BASE_SPEC] = swarmflow_human_base_spec
    extras[TeamHandleKey.SWARMFLOW_CONCURRENCY_GOVERNOR] = swarmflow_concurrency_governor
    extras[TeamHandleKey.SWARMFLOW_BUDGET] = swarmflow_budget
    extras[TeamHandleKey.RELIABILITY_COMPONENTS] = reliability_components
    extras[TeamHandleKey.RELIABILITY_PENDING] = reliability_pending
    extras[TeamHandleKey.PERMISSIONS_OVERRIDE] = permissions_override
    extras[TeamHandleKey.WORKTREE_MANAGER] = worktree_manager
    extras[TeamHandleKey.SWARMFLOW_EXTERNAL_CLI_AGENTS] = swarmflow_external_cli_agents
    extras[TeamHandleKey.SWARMFLOW_EXPERT_SPECS] = dict(swarmflow_expert_specs or {})
    extras[TeamHandleKey.SWARMFLOW_GROUP] = swarmflow_group
    extras[TeamHandleKey.EXPERT_CATALOG] = expert_catalog
    extras[TeamHandleKey.EXPERT_BINDING] = expert_binding
    extras[TeamHandleKey.TASK_EVENT_TRACKER] = task_event_tracker


def _get(context: Any, key: str) -> Any:
    """Return ``context.extras[key]`` defensively (None when absent)."""
    extras = getattr(context, "extras", None) if context is not None else None
    return extras.get(key) if extras else None


def get_team_backend(context: Any) -> Optional["TeamBackend"]:
    """Return the team backend handle from the build context, or None."""
    return _get(context, TeamHandleKey.TEAM_BACKEND)


def get_workspace_manager(context: Any) -> Optional["TeamWorkspaceManager"]:
    """Return the team workspace manager handle, or None."""
    return _get(context, TeamHandleKey.WORKSPACE_MANAGER)


def get_model_allocator(context: Any) -> Optional["ModelAllocator"]:
    """Return the model allocator handle, or None."""
    return _get(context, TeamHandleKey.MODEL_ALLOCATOR)


def get_messager(context: Any) -> Optional["Messager"]:
    """Return the messager handle, or None."""
    return _get(context, TeamHandleKey.MESSAGER)


def get_swarmflow_model_resolver(context: Any) -> Optional[Callable[[str], Any]]:
    """Return the swarmflow worker-model resolver, or None."""
    return _get(context, TeamHandleKey.SWARMFLOW_MODEL_RESOLVER)


def get_swarmflow_worker_base_spec(context: Any) -> Optional["DeepAgentSpec"]:
    """Return the swarmflow worker base spec (teammate/leader spec), or None."""
    return _get(context, TeamHandleKey.SWARMFLOW_WORKER_BASE_SPEC)


def get_swarmflow_human_base_spec(context: Any) -> Optional["DeepAgentSpec"]:
    """Return the swarmflow human-session avatar base spec (human_agent spec), or None."""
    return _get(context, TeamHandleKey.SWARMFLOW_HUMAN_BASE_SPEC)


def get_swarmflow_external_cli_agents(context: Any) -> tuple[Any, ...]:
    """Return the declared external CLI agent entries for swarmflow runs, or empty tuple."""
    return tuple(_get(context, TeamHandleKey.SWARMFLOW_EXTERNAL_CLI_AGENTS) or ())


def get_swarmflow_expert_specs(context: Any) -> dict[str, Any]:
    """Return the swarmflow expert table (member name → entry), or {}."""
    return dict(_get(context, TeamHandleKey.SWARMFLOW_EXPERT_SPECS) or {})


def get_swarmflow_group(context: Any) -> str | None:
    """The team's binding is independent of catalog access and roster size."""
    name = _get(context, TeamHandleKey.SWARMFLOW_GROUP)
    if name:
        return name
    binding = get_expert_binding(context)
    return binding.bound_group.name if binding and binding.bound_group else None


def get_swarmflow_concurrency_governor(context: Any) -> Any:
    """Return the swarmflow concurrency governor, or None."""
    return _get(context, TeamHandleKey.SWARMFLOW_CONCURRENCY_GOVERNOR)


def get_swarmflow_budget(context: Any) -> Any:
    """Return the leader's shared swarmflow ``BudgetLedger``, or None."""
    return _get(context, TeamHandleKey.SWARMFLOW_BUDGET)


def get_expert_catalog(context: Any) -> Optional["ExpertCatalog"]:
    """Return the host's expert catalog (leader only), or None."""
    return _get(context, TeamHandleKey.EXPERT_CATALOG)


def get_expert_binding(context: Any) -> Optional[ExpertBinding]:
    """Return the leader's expert binding (bound AgentGroup, persona workspace), or None."""
    return _get(context, TeamHandleKey.EXPERT_BINDING)


def get_reliability_components(context: Any) -> Optional["ReliabilityComponents"]:
    """Return the reused reliability components handle, or None.

    Present only for members with reliability enabled. The provider factory
    wraps these reused (stateful) components in a fresh rail each cycle.
    """
    return _get(context, TeamHandleKey.RELIABILITY_COMPONENTS)


def get_reliability_pending(context: Any) -> Optional["PendingReliabilityPlan"]:
    """Return the deferred reliability build plan, or None.

    Present when a host extension bus is wired and reliability is enabled:
    the rail factory then hands the plan to a ``PendingReliabilityRail``
    instead of building synchronously. Once the deferred build completes it
    publishes the components into the reuse slot, so later rebuilds read
    those instead and this key stays empty for them.
    """
    return _get(context, TeamHandleKey.RELIABILITY_PENDING)


def get_task_event_tracker(context: Any) -> "TaskOutcomeTracker | TaskRevisionTracker | None":
    """Return the member's shared task notice tracker, or None (leader / no configurator)."""
    return _get(context, TeamHandleKey.TASK_EVENT_TRACKER)


def get_permissions_override(context: Any) -> Optional[dict[str, str]]:
    """Return the per-member permissions override, or None.

    Set by ``AgentConfigurator.setup_agent`` from
    ``TeamRuntimeContext.permissions_override``.  ``None`` when no override
    was specified at spawn time.
    """
    return _get(context, TeamHandleKey.PERMISSIONS_OVERRIDE)


def get_worktree_manager(context: Any) -> Optional["WorktreeManager"]:
    """Return the owner-scoped worktree manager, or None."""
    return _get(context, TeamHandleKey.WORKTREE_MANAGER)


def get_extension_bus(context: Any) -> Optional[Any]:
    """Return the host-initialized extension bus handle, or None.

    Seeded by ``TeamRuntimeManager`` into the spec's build-context extras
    before the leader build paths run; per-member derive copies carry it
    into the rail factories. None means no extension wiring: the policy
    rail then builds its sections locally at construction time.
    """
    return _get(context, TeamHandleKey.EXTENSION_BUS)


__all__ = [
    "ExpertBinding",
    "TeamHandleKey",
    "inject_team_handles",
    "get_team_backend",
    "get_workspace_manager",
    "get_model_allocator",
    "get_messager",
    "get_permissions_override",
    "get_extension_bus",
    "get_swarmflow_model_resolver",
    "get_swarmflow_worker_base_spec",
    "get_swarmflow_human_base_spec",
    "get_swarmflow_concurrency_governor",
    "get_swarmflow_budget",
    "get_reliability_components",
    "get_reliability_pending",
    "get_task_event_tracker",
    "get_worktree_manager",
    "get_swarmflow_external_cli_agents",
    "get_swarmflow_expert_specs",
    "get_swarmflow_group",
    "get_expert_catalog",
    "get_expert_binding",
]
