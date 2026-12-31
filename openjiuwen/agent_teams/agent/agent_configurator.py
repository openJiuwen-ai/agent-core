# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Agent configuration, setup, and initialization for TeamAgent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Optional,
)

from openjiuwen.agent_teams.agent.blueprint import TeamAgentBlueprint
from openjiuwen.agent_teams.agent.infra import TeamInfra
from openjiuwen.agent_teams.agent.payload import SpawnPayloadBuilder
from openjiuwen.agent_teams.agent.resources import PrivateAgentResources
from openjiuwen.agent_teams.goal import resolve_goal_spec, to_stop_config
from openjiuwen.agent_teams.group_chat.tools import group_chat_prompt
from openjiuwen.agent_teams.harness import TeamHarness
from openjiuwen.agent_teams.messager import (
    Messager,
    create_messager,
)
from openjiuwen.agent_teams.paths import (
    team_memory_dir as default_team_memory_dir,
)
from openjiuwen.agent_teams.paths import team_workspace_dir
from openjiuwen.agent_teams.runtime.team_plan import is_team_plan_enabled
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.deep_agent_spec import (
    ProgressiveToolSpec,
    RailSpec,
    SysOperationSpec,
    WorkspaceSpec,
)
from openjiuwen.agent_teams.schema.team import (
    TeamMemberSpec,
    TeamRole,
    TeamRuntimeContext,
    TeamSpec,
)
from openjiuwen.agent_teams.skill.rail_spec import (
    build_team_skill_rail_spec,
    complete_declared_team_skill_rails,
)
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.foundation.llm import ProviderType
from openjiuwen.core.runner.spawn.agent_config import (
    SpawnAgentConfig,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode
from openjiuwen.harness.prompts import resolve_language as _resolve_language

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.member_runtime import MemberRuntime
    from openjiuwen.harness.schema.build_context import BuildContext
    from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec
    from openjiuwen.agent_teams.memory.manager import TeamMemoryManager
    from openjiuwen.agent_teams.models.allocator import Allocation, ModelAllocator
    from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager
    from openjiuwen.agent_teams.workflow.swarmflow_infra import SwarmflowInfra
    from openjiuwen.harness.tools.worktree import WorktreeManager


async def _validate_member_worktree_isolation(
    spec: TeamAgentSpec,
    team_name: str,
    member_name: str,
) -> None:
    """Check the project scope and Git repository before registering a member."""
    from openjiuwen.agent_teams.worktree.session_scope import build_worktree_owner_scope
    from openjiuwen.harness.tools.worktree.git import find_canonical_git_root

    scope = build_worktree_owner_scope(
        team_name=team_name,
        member_name=member_name,
        spec=spec,
    )
    if await find_canonical_git_root(scope.project_dir) is None:
        raise RuntimeError(f"Team worktree isolation project_dir is not in a git repository: {scope.project_dir}")


_TEAM_WORKTREE_BASH_DENY_PATTERNS = [
    r"\bgit(?:\s+(?:-[A-Za-z](?:\s+\S+)?|--[^\s;&|]+(?:=\S+)?))*\s+worktree\s+"
    r"(?:add|remove|prune|move|repair|lock|unlock)\b",
]


def _resolve_team_mode(spec: TeamAgentSpec) -> str:
    if spec.team_mode is not None:
        return spec.team_mode
    # HUMAN_AGENT / PASSIVE_HUMAN predefined members are HITT roster
    # declarations, and BRIDGE_AGENT entries are bridge-to-remote
    # declarations — none is a signal to flip the team away from
    # "default". A roster of ordinary predefined teammates derives
    # "hybrid": the leader keeps its spawn_* tools so the roster can
    # still grow at runtime. Lock it down by setting an explicit
    # "predefined" team_mode.
    avatar_roles = {TeamRole.HUMAN_AGENT, TeamRole.PASSIVE_HUMAN, TeamRole.BRIDGE_AGENT, TeamRole.HOST_MANAGED}
    non_avatar_predefined = [m for m in spec.predefined_members if m.role_type not in avatar_roles]
    return "hybrid" if non_avatar_predefined else "default"


def _apply_team_worktree_shell_guard(rails: list[Any], *, enabled: bool) -> list[Any]:
    """Merge team-managed worktree shell guards into core.sys_operation rails."""
    if not enabled:
        return rails
    from openjiuwen.agent_teams.rails.builtin_elements import SYS_OPERATION

    guarded: list[Any] = []
    found_sys_operation = False
    for rail in rails:
        if getattr(rail, "type", None) != SYS_OPERATION:
            guarded.append(rail)
            continue
        found_sys_operation = True
        params = dict(getattr(rail, "params", None) or {})
        deny_patterns = list(params.get("bash_deny_patterns") or [])
        for pattern in _TEAM_WORKTREE_BASH_DENY_PATTERNS:
            if pattern not in deny_patterns:
                deny_patterns.append(pattern)
        params["bash_deny_patterns"] = deny_patterns
        guarded.append(rail.model_copy(update={"params": params}))
    if not found_sys_operation:
        guarded.append(
            RailSpec(
                type=SYS_OPERATION,
                params={"bash_deny_patterns": list(_TEAM_WORKTREE_BASH_DENY_PATTERNS)},
            )
        )
    return guarded


def _has_team_worktree_shell_guard(rails: list[Any]) -> bool:
    from openjiuwen.agent_teams.rails.builtin_elements import SYS_OPERATION

    for rail in rails:
        if getattr(rail, "type", None) != SYS_OPERATION:
            continue
        params = getattr(rail, "params", None) or {}
        deny_patterns = set(params.get("bash_deny_patterns") or [])
        if all(pattern in deny_patterns for pattern in _TEAM_WORKTREE_BASH_DENY_PATTERNS):
            return True
    return False


class _SwarmflowModelResolver:
    """Resolves ``agent(model=...)`` hints against the live team pool.

    Callable (same contract as the historical closure) so it flows unchanged
    through inject_team_handles → rails → tool_factory → runner → backend.
    ``pool_names`` exposes accepted names so the engine can fail fast on an
    unknown hint before the start event is emitted.
    """

    def __init__(self, team_spec: Any) -> None:
        self._spec = team_spec

    def __call__(self, model_name: str) -> Any:
        """Resolve a ``model`` hint to a worker ``TeamModelConfig``.

        Returns a model *config* (not a built ``Model``): swarmflow workers
        go through the spec build path, where ``DeepAgentSpec.model`` is a
        ``TeamModelConfig`` resolved at construction. ``None`` (no hint)
        falls back to the worker base spec's own model.

        An explicit name that does not resolve RAISES instead of falling
        back: a typo'd model would otherwise silently run on the default
        model while the UI keeps showing the requested name. The engine's
        pre-flight check rejects unknown hints before any side effect;
        this raise backs the non-engine callers (CLI MCP tool set, tool
        gateway) and the shrunk-pool window behind that check.
        """
        resolved = None
        if self._spec is not None:
            from openjiuwen.agent_teams.models.allocator import resolve_member_model

            resolved = resolve_member_model(self._spec, model_name=model_name, model_index=None)
        if resolved is None and model_name:
            raise ValueError(
                f"swarmflow model {model_name!r} not found in the team model pool; "
                "an explicitly requested model never falls back to the default"
            )
        return resolved

    def pool_names(self) -> list[str]:
        """Accepted ``model`` hint names (live read; pool refresh stays visible)."""
        if self._spec is None:
            return []
        return [e.model_name for e in (self._spec.model_pool or [])]


def _derive_expert_binding(spec: TeamAgentSpec) -> Any:
    """What the leader's ``spawn_expert`` needs from the team spec."""
    from openjiuwen.agent_teams.experts.bound_group import bound_agent_group
    from openjiuwen.agent_teams.rails.team_context import ExpertBinding

    base = spec.agents.get("teammate") or spec.agents.get("leader")
    workspace = base.workspace.root_path if base is not None and base.workspace is not None else None
    return ExpertBinding(
        bound_group=bound_agent_group(spec),
        persona_workspace=workspace,
        persona_language=base.language if base is not None else None,
    )


def _derive_swarmflow_worker_base_spec(
    spec: TeamAgentSpec,
    observability_rail_specs: list[Any],
) -> Any:
    """Worker base = teammate spec (leader fallback) + observability rails.

    Workers are "a teammate without team tools": the raw agents[...] spec
    carries teammate capabilities but not the team rails (those are injected
    per member), so a worker built from it has no team tools by construction.
    ``progressive_tool`` is only written when the team opts in, so a team that
    leaves it off keeps the base spec exactly as configured.
    """
    base = spec.agents.get("teammate") or spec.agents.get("leader")
    if base is None:
        return None
    update: dict[str, Any] = {"rails": list(base.rails or []) + observability_rail_specs}
    if spec.progressive_tool:
        update["progressive_tool"] = ProgressiveToolSpec(enabled=True)
    return base.model_copy(update=update)


def _derive_swarmflow_external_cli_agents(spec: TeamAgentSpec) -> tuple[Any, ...]:
    """The swarmflow third-party allowlist lives on the blueprint spec only —
    the runtime ``TeamSpec`` never carries ``external_cli_agents``."""
    return tuple(spec.external_cli_agents)


@dataclass
class _MemberAssembly:
    spec: DeepAgentSpec
    context: BuildContext
    finish: Callable[[Any], MemberRuntime]


class AgentConfigurator:
    """Handles agent configuration, setup, and initialization.

    Responsibilities:
    - Spec and context management
    - Workspace and worktree setup
    - Tool registration
    - Model allocation
    - DeepAgent construction
    """

    def __init__(self, card: AgentCard):
        self._card = card
        self._blueprint: Optional[TeamAgentBlueprint] = None
        self._spawn_payload_builder: Optional[SpawnPayloadBuilder] = None
        self._infra = TeamInfra()
        self._resources = PrivateAgentResources()
        self.leader_allocation: Optional[Allocation] = None
        self._on_teammate_created: Optional[Any] = None

    # ------------------------------------------------------------------
    # Field forwarding to TeamInfra / PrivateAgentResources
    # ------------------------------------------------------------------

    @property
    def infra(self) -> TeamInfra:
        """Return the per-process infrastructure container."""
        return self._infra

    @property
    def resources(self) -> PrivateAgentResources:
        """Return the per-instance runtime resources container."""
        return self._resources

    @property
    def messager(self) -> Optional[Messager]:
        return self._infra.messager

    @messager.setter
    def messager(self, value: Optional[Messager]) -> None:
        self._infra.messager = value

    @property
    def team_backend(self) -> Optional[TeamBackend]:
        return self._infra.team_backend

    @team_backend.setter
    def team_backend(self, value: Optional[TeamBackend]) -> None:
        self._infra.team_backend = value

    @property
    def workspace_manager(self) -> Optional["TeamWorkspaceManager"]:
        return self._infra.workspace_manager

    @workspace_manager.setter
    def workspace_manager(self, value: Optional["TeamWorkspaceManager"]) -> None:
        self._infra.workspace_manager = value

    @property
    def workspace_initialized(self) -> bool:
        return self._infra.workspace_initialized

    @workspace_initialized.setter
    def workspace_initialized(self, value: bool) -> None:
        self._infra.workspace_initialized = value

    @property
    def swarmflow(self) -> Optional["SwarmflowInfra"]:
        return self._infra.swarmflow

    @swarmflow.setter
    def swarmflow(self, value: Optional["SwarmflowInfra"]) -> None:
        self._infra.swarmflow = value

    @property
    def task_manager(self) -> Any:
        return self._infra.task_manager

    @task_manager.setter
    def task_manager(self, value: Any) -> None:
        self._infra.task_manager = value

    @property
    def message_manager(self) -> Any:
        return self._infra.message_manager

    @message_manager.setter
    def message_manager(self, value: Any) -> None:
        self._infra.message_manager = value

    @property
    def harness(self) -> Optional["MemberRuntime"]:
        return self._resources.harness

    @harness.setter
    def harness(self, value: Optional["MemberRuntime"]) -> None:
        self._resources.harness = value

    @property
    def worktree_manager(self) -> Optional["WorktreeManager"]:
        return self._resources.worktree_manager

    @worktree_manager.setter
    def worktree_manager(self, value: Optional["WorktreeManager"]) -> None:
        self._resources.worktree_manager = value

    @property
    def memory_manager(self) -> Optional["TeamMemoryManager"]:
        return self._resources.memory_manager

    @memory_manager.setter
    def memory_manager(self, value: Optional["TeamMemoryManager"]) -> None:
        self._resources.memory_manager = value

    @property
    def model_allocator(self) -> Optional["ModelAllocator"]:
        return self._resources.model_allocator

    @model_allocator.setter
    def model_allocator(self, value: Optional["ModelAllocator"]) -> None:
        self._resources.model_allocator = value

    def configure(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        *,
        member_runtime: Optional["MemberRuntime"] = None,
    ) -> "MemberRuntime":
        """Main entry point: configure infrastructure and build the runtime."""
        self.setup_infra(spec, ctx)
        return self.setup_agent(spec, ctx, member_runtime=member_runtime)

    def setup_infra(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        *,
        on_teammate_created: Callable[[str], Awaitable[None]] | None = None,
        on_teammate_restarted: Callable[[str], Awaitable[bool]] | None = None,
        on_teammate_stopped: Callable[[str], Awaitable[None]] | None = None,
        on_before_team_cleaned: Callable[[], Awaitable[None]] | None = None,
        on_team_cleaned: Callable[[], Awaitable[None]] | None = None,
        on_team_built: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Phase 1: set spec/context, create messager, workspace manager, prepare team backend."""
        agent_spec = self.resolve_agent_spec(
            spec, ctx.role, ctx.member_name, agent_template_spec=ctx.agent_template_spec
        )
        resolved_language = _resolve_language(agent_spec.language)
        self._blueprint = TeamAgentBlueprint(
            card=self._card,
            spec=spec,
            ctx=ctx,
            language=resolved_language,
        )
        self._spawn_payload_builder = SpawnPayloadBuilder(spec, ctx)
        self._on_teammate_created = on_teammate_created

        messager_config = ctx.messager_config
        member_name = ctx.member_name
        if member_name and messager_config and messager_config.node_id != member_name:
            messager_config = messager_config.model_copy(update={"node_id": member_name})

        self.messager = create_messager(messager_config) if messager_config else None

        if spec.workspace and spec.workspace.enabled:
            # Conditional creation: an in-process teammate
            # whose manager was injected by ``share_workspace_cache_with``
            # before ``configure`` already carries the leader's manager —
            # do not overwrite it with a per-agent copy, otherwise the
            # ``_assemble_member_workspace`` reuse check would miss and the
            # teammate would re-scan the team-workspace md files.
            if self.workspace_manager is None:
                self.workspace_manager = self.create_workspace_manager(spec, ctx)

        if ctx.role == TeamRole.LEADER and self.model_allocator is None:
            from openjiuwen.agent_teams.models.allocator import (
                build_model_allocator,
            )

            self.model_allocator = build_model_allocator(spec, ctx.team_spec)

        self.setup_team_backend(
            spec,
            ctx,
            self.messager,
            on_before_team_cleaned=on_before_team_cleaned,
            on_team_cleaned=on_team_cleaned,
            on_team_built=on_team_built,
            on_member_restarted=on_teammate_restarted,
            on_member_stopped=on_teammate_stopped,
        )

        if ctx.role == TeamRole.LEADER and spec.worktree and spec.worktree.enabled:
            self.worktree_manager = self.create_worktree_manager(spec)

        # Tiny-agent model resolver: map a model_name to a TeamModelConfig against
        # the team pool (None when no pool / unknown name). Stored on infra so
        # team-scoped tiny agents and ephemeral callers resolve a model name
        # identically. See openjiuwen.agent_teams.tiny_agent.
        if ctx.team_spec is not None:
            from openjiuwen.agent_teams.models.allocator import resolve_member_model

            def _tiny_model_resolver(model_name: str, _team_spec=ctx.team_spec) -> Any:
                return resolve_member_model(_team_spec, model_name=model_name, model_index=None)

            self._infra.tiny_agent_model_resolver = _tiny_model_resolver

    @staticmethod
    def create_workspace_manager(
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
    ) -> TeamWorkspaceManager:
        from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager

        ws_config = spec.workspace
        team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
        ws_path = ws_config.root_path or str(team_workspace_dir(team_name))
        os.makedirs(ws_path, exist_ok=True)
        team_logger.info("Team workspace directory ensured at {}", ws_path)
        return TeamWorkspaceManager(
            config=ws_config,
            workspace_path=ws_path,
            team_name=team_name,
        )

    def create_worktree_manager(self, spec: TeamAgentSpec) -> WorktreeManager:
        from openjiuwen.harness.tools.worktree import WorktreeCreatedEvent as HarnessWorktreeCreatedEvent
        from openjiuwen.harness.tools.worktree import (
            WorktreeManager,
        )
        from openjiuwen.harness.tools.worktree import WorktreeRemovedEvent as HarnessWorktreeRemovedEvent

        ws_mgr = self.workspace_manager

        event_handler = None
        if ws_mgr is not None or self.messager is not None:

            async def _mirror_worktree_into_workspace(event: Any) -> None:
                """Keep ``.worktree/{slug}`` in lockstep with manager events.

                Translates the generic worktree lifecycle stream into team
                workspace mount/unmount calls. Single-agent callers never
                install this handler, so the symlink view is team-only by
                construction.
                """
                if ws_mgr is not None:
                    if isinstance(event, HarnessWorktreeCreatedEvent):
                        ws_mgr.mount_worktree(event.worktree_name, event.worktree_path)
                    elif isinstance(event, HarnessWorktreeRemovedEvent):
                        ws_mgr.unmount_worktree(event.worktree_name)

                if self.messager is not None and self.team_backend is not None:
                    from openjiuwen.agent_teams.context import get_session_id
                    from openjiuwen.agent_teams.schema.events import TeamTopic

                    message = self._build_team_worktree_event_message(event)
                    if message is None:
                        return
                    try:
                        await self.messager.publish(
                            topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_backend.team_name),
                            message=message,
                        )
                    except Exception as e:
                        team_logger.warning("Failed to publish worktree event: {}", e)

            event_handler = _mirror_worktree_into_workspace

        return WorktreeManager(
            config=spec.worktree,
            event_handler=event_handler,
        )

    @staticmethod
    def _build_team_worktree_event_message(event: Any) -> Any:
        """Translate generic harness worktree events into team bus messages."""
        from openjiuwen.agent_teams.schema.events import (
            EventMessage,
            WorktreeCreatedEvent,
            WorktreeRemovedEvent,
        )
        from openjiuwen.harness.tools.worktree import WorktreeCreatedEvent as HarnessWorktreeCreatedEvent
        from openjiuwen.harness.tools.worktree import WorktreeRemovedEvent as HarnessWorktreeRemovedEvent

        if isinstance(event, HarnessWorktreeCreatedEvent):
            return EventMessage.from_event(
                WorktreeCreatedEvent(
                    worktree_name=event.worktree_name,
                    worktree_path=event.worktree_path,
                    existed=event.existed,
                )
            )
        if isinstance(event, HarnessWorktreeRemovedEvent):
            return EventMessage.from_event(
                WorktreeRemovedEvent(
                    worktree_name=event.worktree_name,
                    worktree_path=event.worktree_path,
                )
            )
        return None

    def setup_agent(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        *,
        member_runtime: Optional["MemberRuntime"] = None,
    ) -> "MemberRuntime":
        assembly = self._prepare_agent(spec, ctx, member_runtime=member_runtime)
        if isinstance(assembly, _MemberAssembly):
            return assembly.finish(None)
        return assembly

    async def setup_agent_async(self, spec: TeamAgentSpec, ctx: TeamRuntimeContext) -> MemberRuntime:
        """Resolve async host providers after deriving the member workspace and model."""
        assembly = self._prepare_agent(spec, ctx)
        if isinstance(assembly, _MemberAssembly):
            parts = await assembly.spec.resolve_parts_async(
                assembly.context, prepare_rails=TeamHarness.prepare_visibility_rails,
            )
            return assembly.finish(parts)
        return assembly

    def _prepare_agent(
        self, spec: TeamAgentSpec, ctx: TeamRuntimeContext, *, member_runtime: MemberRuntime | None = None,
    ) -> MemberRuntime | _MemberAssembly:
        """Phase 2: build the member runtime and set up coordination.

        The default path builds a ``TeamHarness`` over DeepAgent. When
        ``member_runtime`` is supplied (e.g. an ``ExternalCliRuntime`` for an
        external CLI member) -- or built here for a leader whose spec names a
        third-party harness -- it is adopted as-is and the DeepAgent / rail /
        memory setup is skipped — coordination still drives it
        through the same :class:`MemberRuntime` surface.
        """
        leads_external_harness = ctx.role == TeamRole.LEADER and bool(ctx.cli_agent)
        if member_runtime is None and leads_external_harness and self.team_backend is not None:
            # A leader on a third-party harness (``LeaderSpec.cli_agent``).
            # Unlike a spawned member, nobody hands it a runtime: it is built
            # here, session-free, and bound to its session on every start.
            from openjiuwen.agent_teams.spawn.external_leader import build_external_leader_runtime

            member_runtime = build_external_leader_runtime(
                spec,
                ctx,
                agent_id=self._card.id,
                team_backend=self.team_backend,
            )
            if spec.enable_swarmflow and self.swarmflow is None:
                # Same single construction point as the DeepAgent leader's:
                # the team-level container every member's runs draw on.
                from openjiuwen.agent_teams.rails.elements import observability_rail_specs
                from openjiuwen.agent_teams.workflow.swarmflow_infra import build_swarmflow_infra

                self.swarmflow = build_swarmflow_infra(spec, ctx, observability_rail_specs())
        if member_runtime is not None:
            self.harness = member_runtime
            self.memory_manager = None
            # External CLI members (claude/codex): when evolution is on, also
            # build the in-team workspace dir + write B-class identity md (no
            # symlink out of the team tree), mirroring in-process members so
            # evolved values reach the model via the shared cache and survive
            # a session restart. Silently skipped when evolution is off or no
            # shared workspace_manager is wired.
            self._prepare_external_cli_workspace(spec, ctx)
            # This branch returns above before the regular
            # ``_attach_workspace_cache`` call in the DeepAgent path, so the
            # member's ``TeamBackend`` never inherits the leader's manager —
            # ``workspace_cache`` stays None and ``bind_team_tools`` builds the
            # translator with ``ws_cache=None``, falling back to framework
            # defaults instead of the team's evolved C-class tool
            # descriptions/params. Reuse the same attach entry as in-process
            # members so external-CLI cache reads route through the shared
            # manager (no second attach path).
            resolved_language = self._blueprint.language if self._blueprint else "cn"
            self._attach_workspace_cache(spec, ctx, resolved_language)
            self._bind_external_execution_environment(spec, ctx, member_runtime, resolved_language)
            return member_runtime

        agent_spec = self.resolve_agent_spec(
            spec, ctx.role, ctx.member_name, agent_template_spec=ctx.agent_template_spec
        )
        from openjiuwen.agent_teams.experts.template_connectors import attach_template_connectors

        agent_spec = attach_template_connectors(
            agent_spec,
            team_name=(ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name,
            member_name=ctx.member_name or "",
        )
        resolved_language = self._blueprint.language if self._blueprint else _resolve_language(agent_spec.language)
        member_name = ctx.member_name

        ws_spec = agent_spec.workspace or spec.agents.get("leader", agent_spec).workspace
        if ws_spec is None:
            # A team member always owns a workspace -- it is where its
            # artifacts, memory and the .team mount live, and DeepAgent keys
            # its cwd initialisation off it.
            ws_spec = WorkspaceSpec(stable_base=True)
        if ws_spec.stable_base:
            from openjiuwen.agent_teams.team_workspace.binder import (
                prepare_member_workspace,
            )

            team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
            # Block C member-directory linker: flatten the member's real
            # directory out of the team tree, expose it in-team via a link.
            # The root returned is always the in-team ``team_member_workspace_dir``
            # — A/B code never notices the link.
            root_path = prepare_member_workspace(
                team_name=team_name,
                member_name=ctx.member_name or "",
                role=ctx.role,
                leader_member_name=(ctx.team_spec.leader_member_name if ctx.team_spec else None)
                or spec.leader.member_name,
                predefined_members={m.member_name for m in spec.predefined_members},
                member_workspace_prefix=spec.member_workspace_prefix,
            )
            ws_spec = ws_spec.model_copy(update={"root_path": root_path})

        # cwd is a separate layer from the workspace. The workspace stays the
        # member's private artifact directory (memory, Skill visibility
        # declaration); cwd is where shell runs and relative paths resolve. Team
        # isolation moves cwd into the worktree without dragging the workspace
        # along -- otherwise the member's artifacts and its Skill grants would
        # live inside an ephemeral checkout and vanish with it. A projectless
        # team member (no project, no worktree) instead runs in its own
        # isolated ``work/<member>/`` under the shared artifact root, so its
        # intermediate files stay per-member instead of piling up together.
        worktree_path = ctx.worktree_path
        project_root_or_cwd = agent_spec.project_root or agent_spec.cwd or None
        if worktree_path:
            member_cwd = worktree_path
        elif project_root_or_cwd:
            member_cwd = project_root_or_cwd
        elif spec.build_context is not None:
            # No project and no worktree: the platform may allocate a per-member
            # work directory. Derive a member view (so the per-team root and the
            # member name combine) and ask the platform for the work dir.
            member_cwd = spec.build_context.derive(
                member_name=ctx.member_name,
            ).resolve_member_work_dir()
        else:
            member_cwd = None
        member_project_root = project_root_or_cwd

        workspace_root_path = ws_spec.root_path if ws_spec is not None else None
        # The workspace is now always the member's own directory (never the
        # project dir, never a worktree), so it is unconditionally ours to
        # clean up.
        if workspace_root_path and self.team_backend is not None:
            self.team_backend.register_cleanup_path(workspace_root_path)

        model_config = ctx.member_model or agent_spec.model

        sys_operation_spec = agent_spec.sys_operation or SysOperationSpec(
            id=f"{self._card.id}.sys_operation",
            mode=OperationMode.LOCAL,
            work_config=LocalWorkConfig(shell_allowlist=None),
        )
        # Keep ``None`` as auto mode. Image support is cached process-wide by
        # endpoint and model, so team members reuse the main warm-up verdict
        # instead of paying for one probe per member.
        enable_read_image_multimodal = agent_spec.enable_read_image_multimodal
        # Skills are cleared and discovery is switched off on purpose: the
        # DeepAgent factory auto-adds the generic SkillUseRail when either is
        # truthy, and that rail scans the member workspace's own ``skills/``
        # node plus every mounted team directory. A team member instead reads
        # the one shared Skill library through ``core.team.skill_use``, which
        # narrows it by the member's and the team's visibility declarations.
        # ``agent_spec.skills`` is not discarded -- it travels into that rail's
        # params as the member declaration's seed allow-list.
        build_spec = agent_spec.model_copy(
            update={
                "card": self._card,
                "model": model_config,
                "workspace": ws_spec,
                "cwd": member_cwd,
                "project_root": member_project_root,
                "sys_operation": sys_operation_spec,
                "tools": list(agent_spec.tools or []),
                "skills": [],
                "enable_skill_discovery": False,
                "enable_task_loop": True,
                "enable_read_image_multimodal": enable_read_image_multimodal,
            }
        )

        resolved_team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
        teammate_mode = str(spec.teammate_mode)

        team_workspace_path: str | None = None
        if self.workspace_manager:
            team_workspace_path = self.workspace_manager.workspace_path
        # The team's shared final-deliverables directory travels on the build
        # context (platform-filled for projectless members, None for members
        # bound to a project). Surfaced to the team info body by the policy
        # rail only when set, so members with a project keep the bullet off.
        team_outputs_dir: str | None = spec.build_context.team_outputs_dir if spec.build_context is not None else None

        # Decide which team rails this member gets, as declarative RailSpecs.
        # Live handles ride on the build context's extras (injected below); only
        # serializable static config goes in params. Decisions that depend on
        # team config (predefined roster, plan-mode, reliability gating) stay
        # here; "can it build" gates (a missing handle) live in the factories.
        from openjiuwen.agent_teams.rails.elements import (
            TEAM_GOAL,
            TEAM_PLAN_MODE,
            TEAM_POLICY,
            TEAM_RELIABILITY,
            TEAM_TOOL,
            TEAM_TOOL_APPROVAL,
            TEAM_WORKSPACE,
            observability_rail_specs,
        )
        from openjiuwen.agent_teams.rails.registration import (
            ensure_harness_elements_registered,
        )
        from openjiuwen.agent_teams.rails.team_context import inject_team_handles
        from openjiuwen.agent_teams.schema.build_context import BuildContext

        ensure_harness_elements_registered()

        # Observability rail specs — shared by all agents (members + swarmflow
        # workers + scheduled-mode temp reviewers). Two rails, always mounted
        # as a pair: ``core.observability`` owns the agent span itself
        # (harness-level, team-agnostic) and ``core.team.observability`` layers
        # the team identity onto it. Each provider checks is_initialized() —
        # no-op when disabled.
        member_observability_rail_specs = observability_rail_specs()

        # Predefined teams pin their roster — strip every dynamic spawn tool
        # (one per kind of member) from the leader's tool set.
        exclude = (
            ["spawn_teammate", "spawn_human_agent", "spawn_bridge_agent"]
            if _resolve_team_mode(spec) == "predefined"
            else []
        )

        team_rail_specs: list[RailSpec] = [
            RailSpec(
                type=TEAM_TOOL,
                params={
                    "teammate_mode": teammate_mode,
                    "dispatch_mode": spec.dispatch_mode,
                    "bootstrap_mode": spec.bootstrap_mode,
                    "lifecycle": spec.lifecycle,
                    "team_mode": _resolve_team_mode(spec),
                    "exclude_tools": exclude,
                    "qualify_ids": spec.spawn_mode == "inprocess",
                    "team_name": resolved_team_name,
                    # This tool-only flag also retains replies to legacy member requests.
                    "team_permissions_enabled": spec.enable_permissions or self._requires_legacy_approval(spec),
                },
            ),
            RailSpec(
                type=TEAM_POLICY,
                params={
                    "prompt": (ctx.prompt or "") + (
                        group_chat_prompt(spec) if ctx.team_spec.conversation_mode == "group_chat" else ""
                    ),
                    "display_name": ctx.display_name or "",
                    "member_workspace_path": workspace_root_path,
                    "lifecycle": spec.lifecycle,
                    "teammate_mode": teammate_mode,
                    "team_mode": _resolve_team_mode(spec),
                    "dispatch_mode": spec.dispatch_mode,
                    "bootstrap_mode": spec.bootstrap_mode,
                    "base_prompt": agent_spec.system_prompt,
                    "team_workspace_path": team_workspace_path,
                    "team_outputs_dir": team_outputs_dir,
                    "expose_human_agents_to_teammates": spec.expose_human_agents_to_teammates,
                    "steer_batch_size": spec.steer_batch_size,
                    "fork_source": ctx.fork_source or "",
                },
            ),
        ]
        if self.workspace_manager:
            team_rail_specs.append(RailSpec(type=TEAM_WORKSPACE, params={}))

        is_coordinated_teammate = ctx.role.is_coordinated_member and ctx.team_spec
        approval_tools = agent_spec.approval_required_tools or []
        can_request_approval = is_coordinated_teammate and self.team_backend and self.messager
        # When team permissions are enabled the platform-mounted
        # TeamPermissionRail replaces TeamToolApprovalRail.
        if can_request_approval and approval_tools and not spec.enable_permissions:
            team_rail_specs.append(
                RailSpec(
                    type=TEAM_TOOL_APPROVAL,
                    params={
                        "team_name": ctx.team_spec.team_name,
                        "leader_member_name": ctx.team_spec.leader_member_name or "",
                        "tool_names": list(approval_tools),
                    },
                ),
            )

        is_team_plan_leader = ctx.role == TeamRole.LEADER and is_team_plan_enabled(spec)
        if is_team_plan_leader:
            team_rail_specs.append(RailSpec(type=TEAM_PLAN_MODE, params={}))

        # Goal mode: a member's goal follows the task it started, so only
        # members carry the task-tool rail; the leader's goal is the user's
        # request and needs no tool hook.
        goal_spec = resolve_goal_spec(spec, ctx)
        if goal_spec is not None and ctx.role != TeamRole.LEADER and self.team_backend:
            team_rail_specs.append(RailSpec(type=TEAM_GOAL, params={}))

        reliability_cfg = spec.reliability
        reliability_components = None
        reliability_pending = None

        # Build the per-member context that carries the team live handles in
        # extras. With a platform-supplied build_context, derive a per-member
        # view and decouple its extras (so members never share handles /
        # caches); otherwise synthesize a minimal context.
        # Workspace root controls where the agent runs; project_dir controls
        # project-scoped providers such as LSP and prompt workspace context.
        # Keep both on the same worktree to avoid a teammate running in the
        # isolated checkout while project-aware capabilities still point at
        # the original repository.
        # Derived ahead of the rail-spec sections: the deferred reliability
        # plan below publishes into this member's decoupled extras, so it
        # must already exist here.
        member_project_dir = ctx.worktree_path if ctx.worktree_path else None
        if spec.build_context is not None:
            context_overrides: dict[str, Any] = {
                "member_name": member_name,
                "role": ctx.role.value,
                "language": resolved_language,
                "member_card_id": self._card.id,
            }
            if member_project_dir:
                context_overrides["project_dir"] = member_project_dir
            member_build_context = spec.build_context.derive(
                **context_overrides,
            )
            member_build_context.extras = dict(member_build_context.extras)
        else:
            member_build_context = BuildContext(
                language=resolved_language,
                member_name=member_name,
                role=ctx.role.value,
                member_card_id=self._card.id,
                project_dir=member_project_dir,
            )
        if ctx.agent_template_ref:
            member_build_context.extras["team.agent_template_ref"] = dict(ctx.agent_template_ref)

        if reliability_cfg and reliability_cfg.enabled and member_name:
            role_value = ctx.role.value
            is_leader = role_value == "leader"
            # Leader uses a LocalAnomalyReporter (no messager needed); teammates
            # need one for the cross-process EventAnomalyReporter.
            if role_value in reliability_cfg.monitor_roles and (is_leader or self.messager):
                from openjiuwen.agent_teams.reliability.factory import (
                    build_reliability_components,
                )
                from openjiuwen.agent_teams.rails.team_context import (
                    TeamHandleKey,
                    get_extension_bus,
                )

                extension_bus = (
                    get_extension_bus(spec.build_context)
                    if spec.build_context is not None
                    else None
                )
                # Build the stateful core once here (single writer of extras) and
                # inject it below; each native rebuild wraps it in a fresh rail so
                # detector windows / the leader sink survive across run cycles.
                # With a host extension bus the build defers: the rail factory
                # gets a pending plan and completes it on first invoke — the
                # synchronous build chain cannot await the event chain. The
                # plan publishes into the member's decoupled extras (derived
                # above): that is the dict the rail factory reads on rebuild,
                # and writing the shared spec context would never reach it.
                if extension_bus is None:
                    reliability_components = build_reliability_components(
                        reliability_cfg,
                        member_name=member_name,
                        messager=self.messager,
                        team_name=resolved_team_name,
                        sender_id=member_name,
                        is_leader=is_leader,
                    )
                else:
                    from openjiuwen.agent_teams.extensions.models import (
                        TeamReliabilityBuildInput,
                        TeamReliabilityContext,
                    )
                    from openjiuwen.agent_teams.reliability.pending_rail import (
                        PendingReliabilityPlan,
                    )

                    member_extras = member_build_context.extras

                    def _publish_reliability(components: Any) -> None:
                        """Land the built components in the member's reuse slot.

                        The member extras is decoupled from the shared spec
                        context: the rail factory reads it on rebuild, while
                        the shared context never sees a member's components.
                        Retiring the pending plan in the same write keeps a
                        later rebuild from re-planning once the components
                        are in place.
                        """
                        member_extras[TeamHandleKey.RELIABILITY_COMPONENTS] = components
                        member_extras.pop(TeamHandleKey.RELIABILITY_PENDING, None)

                    reliability_pending = PendingReliabilityPlan(
                        build_input=TeamReliabilityBuildInput(
                            team_name=resolved_team_name,
                            role=ctx.role,
                            member_name=member_name,
                        ),
                        context=TeamReliabilityContext(
                            enabled=reliability_cfg.enabled,
                            monitor_roles=tuple(reliability_cfg.monitor_roles),
                            detectors=reliability_cfg.detectors,
                            policy=reliability_cfg.policy,
                            restart_intensity=reliability_cfg.restart_intensity,
                        ),
                        bus=extension_bus,
                        factory_kwargs={
                            "messager": self.messager,
                            "team_name": resolved_team_name,
                            "sender_id": member_name,
                            "is_leader": is_leader,
                        },
                        publish=_publish_reliability,
                    )
                team_rail_specs.append(
                    RailSpec(
                        type=TEAM_RELIABILITY,
                        params={
                            "reliability_cfg": reliability_cfg.model_dump(),
                            "team_name": resolved_team_name,
                            "sender_id": member_name,
                            "is_leader": is_leader,
                        },
                    ),
                )

        # Swarmflow shared infrastructure (worker-model resolver / worker +
        # human base specs / concurrency governor / budget ledger /
        # external-CLI allowlist / expert table). It is a team-level
        # singleton — one governor and one ledger across every member —
        # hosted on the leader's TeamInfra: the leader constructs the
        # container once (gate unchanged: role + ``enable_swarmflow``) and
        # re-uses it on later setups, while an in-process teammate reads
        # the instance injected by ``share_swarmflow_with`` before
        # configure. A member with no injection keeps every field empty,
        # and the tool factory's resolver gate then drops ``swarmflow``
        # from its tool set.
        swarmflow_model_resolver: Optional[Callable[[str], Any]] = None
        swarmflow_worker_base_spec = None
        swarmflow_human_base_spec = None
        swarmflow_concurrency_governor = None
        swarmflow_budget = None
        swarmflow_external_cli_agents: tuple[Any, ...] = ()
        swarmflow_expert_specs: dict[str, Any] = {}
        infra = self.swarmflow
        if infra is None and ctx.role == TeamRole.LEADER and spec.enable_swarmflow:
            from openjiuwen.agent_teams.workflow.swarmflow_infra import build_swarmflow_infra

            infra = build_swarmflow_infra(spec, ctx, member_observability_rail_specs)
            self.swarmflow = infra
        if infra is not None:
            swarmflow_model_resolver = infra.model_resolver
            swarmflow_worker_base_spec = infra.worker_base_spec
            swarmflow_human_base_spec = infra.human_base_spec
            swarmflow_concurrency_governor = infra.concurrency_governor
            swarmflow_budget = infra.budget
            swarmflow_external_cli_agents = infra.external_cli_agents
            swarmflow_expert_specs = infra.expert_specs

        # The host's expert catalog backs the leader's expert tools; members
        # never get it (spawning is a leader capability).
        expert_catalog = None
        expert_binding = None
        if ctx.role == TeamRole.LEADER:
            from openjiuwen.agent_teams.experts.catalog import get_process_expert_catalog

            expert_catalog = get_process_expert_catalog()
            if expert_catalog is not None:
                expert_binding = _derive_expert_binding(spec)

        # One task notice tracker per member, owned here: every rebuilt policy
        # rail borrows it through extras and the TeamHarness is handed it, so
        # the rail and the event-driven announcement share one baseline (F_129).
        if ctx.role != TeamRole.LEADER and self._resources.task_event_tracker is None:
            from openjiuwen.agent_teams.team_context import build_task_event_tracker

            self._resources.task_event_tracker = build_task_event_tracker(
                spec.dispatch_mode, team_backend=self.team_backend, member_name=member_name
            )

        inject_team_handles(
            member_build_context.extras,
            team_backend=self.team_backend,
            workspace_manager=self.workspace_manager,
            model_allocator=self.model_allocator,
            messager=self.messager,
            swarmflow_model_resolver=swarmflow_model_resolver,
            swarmflow_worker_base_spec=swarmflow_worker_base_spec,
            swarmflow_human_base_spec=swarmflow_human_base_spec,
            swarmflow_concurrency_governor=swarmflow_concurrency_governor,
            swarmflow_budget=swarmflow_budget,
            swarmflow_external_cli_agents=swarmflow_external_cli_agents,
            swarmflow_expert_specs=swarmflow_expert_specs,
            swarmflow_group=getattr(infra, "agent_group_name", None) or spec.agent_group_name,
            reliability_components=reliability_components,
            reliability_pending=reliability_pending,
            permissions_override=ctx.permissions_override,
            worktree_manager=self.worktree_manager,
            expert_catalog=expert_catalog,
            expert_binding=expert_binding,
            task_event_tracker=self._resources.task_event_tracker,
        )

        # Fold the team rails into the spec rails (after the user rails, to keep
        # the init order consistent with the legacy mount order).
        team_rail_specs.extend(member_observability_rail_specs)
        base_rails = _apply_team_worktree_shell_guard(
            list(build_spec.rails or []),
            enabled=ctx.role in {TeamRole.LEADER, TeamRole.TEAMMATE, TeamRole.EXTERNAL_CLI},
        )
        if ctx.role in {
            TeamRole.LEADER,
            TeamRole.TEAMMATE,
            TeamRole.EXTERNAL_CLI,
        } and not _has_team_worktree_shell_guard(base_rails):
            team_logger.warning(
                "Team-managed worktree shell guard was not applied for member {} because core.sys_operation is absent",
                member_name,
            )
        # Declared last, once base_rails is final: whether the Skill rail brings
        # its own read_file / bash fallback depends on a system-operation rail
        # being present, and a blueprint that declares its own Skill rail keeps it.
        # A blueprint that declared a bare team Skill rail is completed first --
        # it owns the exposure mode, but only the member is knowable here.
        member_workspace_path = ws_spec.root_path
        base_rails = complete_declared_team_skill_rails(
            base_rails,
            team_name=resolved_team_name,
            member_name=member_name,
            config_skills=agent_spec.skills,
            team_workspace_path=team_workspace_path,
            member_workspace_path=member_workspace_path,
        )
        skill_rail_spec = build_team_skill_rail_spec(
            team_name=resolved_team_name,
            member_name=member_name,
            config_skills=agent_spec.skills,
            declared_rails=base_rails,
            team_workspace_path=team_workspace_path,
            member_workspace_path=member_workspace_path,
        )
        if skill_rail_spec is not None:
            team_rail_specs.append(skill_rail_spec)
        build_spec = build_spec.model_copy(
            update={"rails": base_rails + team_rail_specs},
        )

        # Attach the evolvable-workspace cache BEFORE the harness build so
        # the rail factories mint their A-class loaders against it — a fresh
        # instance (first build / COLD_RECOVER) whose cache attached
        # afterwards would bind the framework read-only loader and never
        # see the team's evolved prompt values.
        self._attach_workspace_cache(spec, ctx, resolved_language)

        def finish(parts: Any) -> MemberRuntime:
            self.harness = TeamHarness.build(
                agent_spec=build_spec,
                resolved_parts=parts,
                role=ctx.role,
                member_name=member_name,
                initial_plan_mode=is_team_plan_leader,
                build_context=member_build_context,
                task_event_tracker=self._resources.task_event_tracker,
                goal=to_stop_config(goal_spec) if goal_spec is not None else None,
                track_completed_turn_fork=(
                    spec.enable_fork and spec.spawn_mode == "inprocess" and ctx.role == TeamRole.TEAMMATE
                ),
            )

            # A member's own model calls (decision / tool use / script generation)
            # bill the session budget — NOT the per-run budget. Every member whose
            # swarmflow handles are wired carries this rail (the leader that
            # constructed them, an in-process teammate that received the share):
            # "whoever holds the ledger bills it", so teammate loops draw down the
            # same session pool the leader's and the workers' calls do. The
            # per-run ledger is passed as None so the rail only adds to the
            # session pool; a member without injected handles mounts no rail
            # (behaviour unchanged). TinyAgent intent classify gets the same
            # treatment in avatar_session_backend.
            if swarmflow_budget is not None:
                from openjiuwen.agent_teams.workflow.backends.budget_rail import SwarmflowBudgetRail

                self.harness.add_rail(SwarmflowBudgetRail(swarmflow_budget, workflow_budget=None))
            organization_workspace_manager = getattr(self.team_backend, "organization_workspace_manager", None)
            if organization_workspace_manager is not None and workspace_root_path:
                organization_workspace_manager.mount_into_workspace(workspace_root_path)
                from openjiuwen.agent_teams.organization.workspace_rail import (
                    OrganizationWorkspaceRail,
                )

                self.harness.add_rail(
                    OrganizationWorkspaceRail(
                        organization_workspace_manager,
                        team_id=resolved_team_name,
                        member_name=member_name,
                        summary_team=bool((spec.metadata or {}).get("summary_team")),
                    )
                )

            # Team memory manager (only when explicitly enabled in the spec).
            self.memory_manager = self._build_memory_manager(spec, ctx, agent_spec, resolved_language, member_name)

            # Assembly: write the evolvable workspace files (idempotent on every
            # spawn / session recovery).
            self._assemble_member_workspace(spec, ctx, resolved_language)

            return self.harness

        return _MemberAssembly(build_spec, member_build_context, finish)

    def _build_memory_manager(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        agent_spec: Any,
        resolved_language: str,
        member_name: Optional[str],
    ) -> Optional[TeamMemoryManager]:
        if not (spec.memory and spec.memory.enabled):
            return None

        from openjiuwen.agent_teams.memory.config import resolve_embedding_config
        from openjiuwen.agent_teams.memory.manager import TeamMemoryManager
        from openjiuwen.agent_teams.memory.manager_params import TeamMemoryManagerParams

        resolved_team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
        resolved_embedding = resolve_embedding_config(spec.memory)

        # Temporary lifecycle: read-only source points to the parent
        # agent's workspace so the team can inherit prior memories without
        # mutating them.
        read_only_source = spec.memory.parent_workspace_path if spec.lifecycle == "temporary" else None

        # Persistent lifecycle: pick the explicit team_memory_dir if set,
        # otherwise fall back to the standard layout under team_home.
        team_memory_dir = None
        if spec.memory.shared_memory and spec.lifecycle == "persistent":
            team_memory_dir = spec.memory.team_memory_dir or str(default_team_memory_dir(resolved_team_name))

        agent_workspace = self.harness.workspace if self.harness else None
        sys_operation = self.harness.sys_operation if self.harness else None

        params = TeamMemoryManagerParams(
            member_name=member_name or "",
            team_name=resolved_team_name,
            role=ctx.role.value,
            lifecycle=spec.lifecycle,
            scenario=spec.memory.scenario,
            embedding_config=resolved_embedding,
            workspace=agent_workspace,
            sys_operation=sys_operation,
            team_memory_dir=team_memory_dir,
            language=resolved_language,
            prompt_mode=spec.memory.member_memory_prompt_mode,
            enable_auto_extract=(spec.memory.auto_extract and spec.lifecycle == "persistent"),
            read_only_source_workspace=read_only_source,
            db=self.team_backend.db if self.team_backend else None,
            task_manager=self.task_manager,
            extraction_model=None,
            timezone_offset_hours=spec.memory.timezone_offset_hours,
        )
        return TeamMemoryManager(params)

    @classmethod
    def _requires_legacy_approval(cls, spec: TeamAgentSpec) -> bool:
        """Derive reply capability from specs usable by coordinated members."""
        candidates = [
            cls.resolve_agent_spec(spec, member.role_type, member.member_name)
            for member in spec.predefined_members
            if member.role_type.is_coordinated_member
        ]
        if _resolve_team_mode(spec) != "predefined":
            candidates.extend(cls.resolve_agent_spec(spec, role) for role in TeamRole if role.is_coordinated_member)
            from openjiuwen.agent_teams.constants import RESERVED_MEMBER_NAMES
            from openjiuwen.agent_teams.tools.tool_member import validate_member_name

            reserved = RESERVED_MEMBER_NAMES | {spec.leader.member_name}
            other_members = {
                member.member_name for member in spec.predefined_members
                if not member.role_type.is_coordinated_member
            }
            candidates.extend(
                cls.resolve_agent_spec(spec, TeamRole.TEAMMATE, name)
                for name in spec.agents
                if name not in reserved and name not in other_members and validate_member_name(name) is None
            )
        return any(agent_spec.approval_required_tools for agent_spec in candidates)

    @staticmethod
    def resolve_agent_spec(
        spec: TeamAgentSpec,
        role: TeamRole,
        member_name: Optional[str] = None,
        *,
        agent_template_spec: Optional[dict[str, Any]] = None,
    ):
        """Select the ``DeepAgentSpec`` a member is built from.

        A member's own ``agents[<member>]`` entry wins (predefined members,
        already assembled by the host). A member spawned from an expert
        template (``spawn_expert``) carries the template's capability
        snapshot instead, applied to the shared base spec. Everyone else uses
        the shared base for its role.
        """
        if member_name and member_name in spec.agents:
            return spec.agents[member_name]
        base = spec.agents.get(role.value) or spec.agents.get("teammate") or spec.agents["leader"]
        if agent_template_spec:
            from openjiuwen.agent_teams.experts.template_member import apply_template_snapshot

            return apply_template_snapshot(base, agent_template_spec)
        return base

    def setup_team_backend(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        messager: Messager,
        *,
        on_before_team_cleaned: Callable[[], Awaitable[None]] | None = None,
        on_team_cleaned: Callable[[], Awaitable[None]] | None = None,
        on_team_built: Callable[[], Awaitable[None]] | None = None,
        on_member_restarted: Callable[[str], Awaitable[bool]] | None = None,
        on_member_stopped: Callable[[str], Awaitable[None]] | None = None,
    ) -> TeamBackend:
        """Construct the TeamBackend and register cleanup paths.

        Tool wiring is done by ``TeamToolRail`` during the agent's lazy
        rail init, so this stage only owns the backend itself plus the
        team / workspace cleanup-path registry.

        Args:
            on_team_cleaned: Optional async callback threaded into the
                ``TeamBackend`` so the hosting ``TeamAgent`` is notified
                on the ``clean_team`` success path. Wired for every role;
                only the leader can ever fire it (``clean_team`` is a
                leader-only tool).
            on_before_team_cleaned: Optional async callback threaded into
                ``TeamBackend`` before the team DB row is deleted. Cleanup
                that needs member metadata should be wired here.
            on_team_built: Optional async callback threaded into the
                ``TeamBackend`` so the hosting ``TeamAgent`` can persist
                DB lifecycle state after ``build_team`` succeeds.
            on_member_restarted: Optional async callback used to rebuild a
                member runtime after ERROR is claimed for recovery.
            on_member_stopped: Optional async callback used to clean a stale
                runtime handle when an ERROR member is shut down directly.
        """
        from openjiuwen.agent_teams.schema.status import MemberMode
        from openjiuwen.agent_teams.spawn.shared_resources import get_shared_db

        team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or "default"
        db = get_shared_db(ctx.db_config)
        organization_id = None
        if spec.metadata:
            organization_id = spec.metadata.get("organization_id")
        org_task_manager = None
        org_message_service = None
        organization_workspace_manager = None
        if organization_id:
            from openjiuwen.agent_teams.context import get_session_id
            from openjiuwen.agent_teams.organization.pool import get_process_org_manager
            from openjiuwen.agent_teams.organization.workspace import (
                get_organization_workspace_manager,
            )

            organization_session_id = get_session_id() or "default"
            org_manager = get_process_org_manager(
                organization_id=str(organization_id),
                db=db,
                messager=messager,
                session_id=organization_session_id,
            )
            org_task_manager = org_manager.task_pool
            org_message_service = org_manager.message_service
            organization_workspace_manager = get_organization_workspace_manager(
                str(organization_id), organization_session_id
            )

        is_leader = ctx.role == TeamRole.LEADER
        current_member_name = ctx.member_name or (ctx.team_spec.leader_member_name if ctx.team_spec else "")
        current_agent_spec = self.resolve_agent_spec(
            spec, ctx.role, ctx.member_name, agent_template_spec=ctx.agent_template_spec
        )
        current_model_config = ctx.member_model or current_agent_spec.model
        current_model_name = None
        current_model_provider = None
        if current_model_config is not None:
            request_config = current_model_config.model_request_config
            if request_config is not None:
                current_model_name = request_config.model_name
            provider = current_model_config.model_client_config.client_provider
            current_model_provider = provider.value if isinstance(provider, ProviderType) else provider

        async def validate_worktree_isolation(member_name: str) -> None:
            """Validate the member's worktree scope and repository before registration."""
            await _validate_member_worktree_isolation(spec, team_name, member_name)

        agent_team = TeamBackend(
            team_name=team_name,
            member_name=current_member_name,
            is_leader=is_leader,
            db=db,
            messager=messager,
            teammate_mode=MemberMode(str(spec.teammate_mode)),
            predefined_members=spec.predefined_members or None,
            model_allocator=self.model_allocator,
            leader_allocation=self.leader_allocation if is_leader else None,
            model_pool_provider=lambda: list(ctx.team_spec.model_pool) if ctx.team_spec is not None else [],
            current_model_name=current_model_name,
            current_model_provider=current_model_provider,
            leader_prompt=ctx.prompt if is_leader else "",
            enable_hitt=spec.enable_hitt,
            enable_bridge=spec.enable_bridge,
            dispatch_mode=spec.dispatch_mode,
            # A member follows the team's settled value (``team_info``); the
            # leader settles it itself in ``build_team``, from the spec ceiling.
            enable_task_verification=(
                spec.enable_task_verification if is_leader else ctx.task_verification(spec.enable_task_verification)
            ),
            enable_message_delivery_modes=spec.enable_message_delivery_modes,
            enable_member_messaging=spec.enable_member_messaging,
            max_subtask_depth=spec.max_subtask_depth,
            enable_fork=spec.enable_fork,
            leader_forkable=spec.leader.cli_agent is None,
            enable_member_goal=spec.member_goal is not None,
            evolution_enabled=spec.evolution_enabled,
            member_workspace_prefix=spec.member_workspace_prefix,
            external_cli_agents=spec.external_cli_agents,
            on_before_team_cleaned=on_before_team_cleaned,
            on_team_cleaned=on_team_cleaned,
            on_team_built=on_team_built,
            on_member_started=self._on_teammate_created,
            on_member_restarted=on_member_restarted,
            on_member_stopped=on_member_stopped,
            on_explicit_member_change=(
                spec.build_context.extras.get("team.on_explicit_member_change")
                if spec.build_context is not None else None
            ),
            validate_worktree_isolation=validate_worktree_isolation,
            leader_member_name=ctx.team_spec.leader_member_name if ctx.team_spec else None,
            org_task_manager=org_task_manager,
            org_message_service=org_message_service,
            organization_workspace_manager=organization_workspace_manager,
        )

        def _snapshot_length() -> int:
            h = self.harness
            if h is not None and hasattr(h, "get_deep_agent"):
                native = h.get_deep_agent()
                if native is not None:
                    return len(native.get_current_context())
            return 0

        agent_team.conversation_mode = ctx.team_spec.conversation_mode if ctx.team_spec else "team"
        agent_team.group_chat_spec = spec
        agent_team.set_snapshot_length(_snapshot_length)

        self.team_backend = agent_team
        self.task_manager = agent_team.task_manager
        self.message_manager = agent_team.message_manager
        if hasattr(self.task_manager, "team_outputs_dir"):
            self.task_manager.team_outputs_dir = (
                spec.build_context.team_outputs_dir if spec.build_context is not None else None
            )

        if self.workspace_manager:
            agent_team.register_cleanup_path(self.workspace_manager.workspace_path)

        return agent_team

    def update_model_pool(self, new_pool: list) -> None:
        if self.ctx is None or self.ctx.team_spec is None:
            return
        from openjiuwen.agent_teams.models import build_model_allocator, inherit_pool_ids

        merged = inherit_pool_ids(self.ctx.team_spec.model_pool, list(new_pool))
        # Build and validate the replacement before mutating the live spec.
        candidate_spec = self.ctx.team_spec.model_copy(update={"model_pool": merged})
        new_allocator = build_model_allocator(self.spec, candidate_spec)
        self.ctx.team_spec.model_pool = merged
        self.model_allocator = new_allocator
        if self.team_backend is not None:
            self.team_backend.update_model_allocator(new_allocator)

    def attach_model_allocator(
        self,
        allocator: ModelAllocator,
        *,
        leader_allocation: Optional[Allocation] = None,
    ) -> None:
        self.model_allocator = allocator
        self.leader_allocation = leader_allocation

    def restore_allocator_state(self, state: dict) -> None:
        if self.model_allocator is not None:
            self.model_allocator.load_state_dict(state)

    def build_spawn_payload(
        self,
        ctx: TeamRuntimeContext,
        *,
        initial_message: Optional[str] = None,
    ) -> dict[str, Any]:
        return self._spawn_payload_builder.build_spawn_payload(ctx, initial_message=initial_message)

    def build_member_context(self, member_spec: TeamMemberSpec) -> TeamRuntimeContext:
        return self._spawn_payload_builder.build_member_context(member_spec)

    def build_member_messager_config(self, member_name: str):
        return self._spawn_payload_builder.build_member_messager_config(member_name)

    def build_spawn_config(self, ctx: TeamRuntimeContext) -> SpawnAgentConfig:
        return self._spawn_payload_builder.build_spawn_config(ctx)

    @property
    def blueprint(self) -> Optional[TeamAgentBlueprint]:
        """Return the static assembly blueprint, or None before configure()."""
        return self._blueprint

    @property
    def spec(self) -> Optional[TeamAgentSpec]:
        return self._blueprint.spec if self._blueprint else None

    @property
    def ctx(self) -> Optional[TeamRuntimeContext]:
        return self._blueprint.ctx if self._blueprint else None

    @property
    def team_spec(self) -> Optional[TeamSpec]:
        if self.ctx is None:
            return None
        return self.ctx.team_spec

    @property
    def role(self) -> TeamRole:
        if self.ctx is None:
            return TeamRole.LEADER
        return self.ctx.role

    @property
    def lifecycle(self) -> str:
        if self.spec is None:
            return "temporary"
        return self.spec.lifecycle

    @property
    def member_name(self) -> Optional[str]:
        return self.ctx.member_name if self.ctx else None

    @property
    def team_name(self) -> Optional[str]:
        if self.ctx and self.ctx.team_spec:
            return self.ctx.team_spec.team_name
        return None

    # ── evolvable-workspace assembly ──────────────────────────────────────

    def _attach_workspace_cache(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        resolved_language: str,
    ) -> None:
        """Create (or reuse) the evolvable-workspace cache and attach it.

        Runs **before** ``TeamHarness.build`` so the rail factories mint their
        A-class loaders against an already-attached cache — without this, a
        fresh instance (first build / COLD_RECOVER) would bind the framework
        read-only loader and the team's evolved prompt values would never
        reach the model. Idempotent: a manager that already carries a cache
        (in-process teammate sharing the leader's manager via
        ``share_workspace_cache_with``) is reused, never re-created.

        Also called from the external-CLI branch of ``setup_agent``: that
        branch returns before the DeepAgent path, but the member's
        ``TeamBackend`` still needs its cache reads routed to the shared
        manager so ``bind_team_tools`` (in-process claude SDK path) sees
        evolved C-class tool descriptions/params. When the leader's manager
        already carries a cache (the normal case for a spawned teammate), the
        reuse branch below attaches it and returns; a cache-less manager
        falls through to create one.

        Skips silently when the member has no team context (single-agent
        without a team spec) or evolution is off.
        """
        team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
        member_name = ctx.member_name
        if not member_name:
            return

        from openjiuwen.agent_teams.team_workspace.workspace_store import WorkspaceStore

        evolution_enabled = True
        if ctx.team_spec is not None:
            evolution_enabled = ctx.team_spec.evolution_enabled
        if not evolution_enabled:
            # Evolution disabled: no cache object is built — the manager
            # carries None and every read falls back to framework / DB.
            return

        # Team-level cache reuse: in-process teammates share
        # the leader's manager by reference via ``share_workspace_cache_with``
        # (run before configure). When the manager already carries a cache,
        # just route the backend's reads to it — the leader's one cache
        # instance is the team's single source of truth.
        if self.workspace_manager is not None and self.workspace_manager.workspace_cache is not None:
            if self.team_backend is not None:
                self.team_backend.attach_workspace_manager(self.workspace_manager)
            team_logger.info(
                "[workspace] {} reuses team-level cache (shared manager)",
                member_name,
            )
            return

        # Create the evolvable-workspace cache object so every read-side
        # consumer binds the same instance. An empty object:
        # no proactive build, no file scan. Values fill lazily on the first
        # ``get*`` (miss reads the file once, then hits) and drop on the
        # Runner finally pause path via ``invalidate``.
        from openjiuwen.agent_teams.team_workspace.workspace_cache import WorkspaceCache

        store = WorkspaceStore()
        cache = WorkspaceCache(
            store,
            team_name,
            language=resolved_language,
        )
        # One cache instance lives on the workspace manager — every
        # read-side consumer (backend overlay via the manager delegation,
        # rails / worker backend / tiny agent / scheduler) takes the same
        # instance through ``manager.workspace_cache``.
        if self.workspace_manager is not None:
            self.workspace_manager.attach_workspace_cache(cache)
        # Route backend cache reads to the manager (single source of truth):
        # A-class rail factories and the B-class member overlay
        # read ``team_backend.workspace_cache``, which delegates to the
        # manager's resident instance.
        if self.team_backend is not None:
            self.team_backend.attach_workspace_manager(self.workspace_manager)

    def _bind_external_execution_environment(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        member_runtime: "MemberRuntime",
        language: str,
    ) -> None:
        """Give an external harness member the same environment policy as a native one.

        A native member's ``BuildContext.resolve_execution_environment`` is
        bound to its ``AbilityManager``; a third-party harness has none, so the
        same per-member resolver is handed to the runtime and applied to the
        provider process on every start. Without a platform build context
        there is no policy to resolve.
        """
        bind = getattr(member_runtime, "bind_execution_environment", None)
        if bind is None or spec.build_context is None:
            return
        from openjiuwen.agent_teams.rails.team_context import inject_team_handles

        member_build_context = spec.build_context.derive(
            member_name=ctx.member_name or "",
            role=ctx.role.value,
            language=language,
            member_card_id=self._card.id,
        )
        # Per-member extras, as for a native member: never share the base dict.
        member_build_context.extras = dict(member_build_context.extras)
        inject_team_handles(member_build_context.extras, team_backend=self.team_backend)
        bind(member_build_context.resolve_execution_environment)

    def _prepare_external_cli_workspace(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
    ) -> None:
        """Ensure the external CLI member's in-team workspace exists and seed
        B-class identity md (no symlink out of the team tree).

        Mirrors what ``_assemble_member_workspace`` does for an in-process
        teammate, but the CLI member's workspace is a pure in-team directory
        (``workspaces/<m>_workspace/``) — no symlink out of the team tree, no
        ref count. The identity md is primed into the shared workspace cache
        (the leader's, injected via ``share_workspace_cache_with`` before
        ``configure``), so evolved values reach the leader's roster overlay
        and survive a session restart re-read.

        Skips silently when evolution is disabled or the member has no shared
        workspace manager (``spec.workspace`` not enabled) — in those cases the
        CLI member keeps its lightweight behaviour and identity lives in the DB
        only.
        """
        if not spec.evolution_enabled:
            return
        if self.workspace_manager is None:
            return
        member_name = ctx.member_name
        if not member_name:
            return
        team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
        # Pure in-team directory (same layout as the leader's): mkdir, no link.
        from openjiuwen.agent_teams.paths import team_member_workspace_dir

        team_member_workspace_dir(team_name, member_name).mkdir(parents=True, exist_ok=True)
        # B-class identity md write + cache prime. ``resolved_language`` is
        # unused for member identity (no lang suffix); pass empty string.
        self._assemble_member_workspace(spec, ctx, "")

    def _assemble_member_workspace(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        resolved_language: str,
    ) -> None:
        """Seed the evolvable B-class member files (write side only).

        Runs on every spawn / session recovery inside ``setup_agent`` and is
        idempotent: existing directories, junctions and baselines are reused.
        The cache attach itself happens earlier in ``setup_agent`` (via
        ``_attach_workspace_cache``, before the harness build) — this method
        only writes the B-class member identity files and primes the shared
        cache with the final bodies.

        Skips silently when the member has no team context (single-agent)
        or when the evolution mechanism is disabled.
        """
        team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
        member_name = ctx.member_name
        if not member_name:
            return
        if not spec.evolution_enabled:
            # Evolution disabled: the write side is off — no B-class file.
            return

        from openjiuwen.agent_teams.team_workspace.assembler import WorkspaceAssembler
        from openjiuwen.agent_teams.team_workspace.workspace_store import WorkspaceStore

        # B-class member values come from the runtime context (mirrors the DB
        # row / evolved md). Team-level files (system prompt templates, tool
        # descriptions, team identity) are written earlier — at
        # ``coordination.start`` (framework-source A/C baselines) and at
        # ``build_team`` (team identity) — not in per-member assembly.
        member_desc = ctx.desc or None
        member_prompt = ctx.prompt or None

        store = WorkspaceStore()
        cache = self.workspace_manager.workspace_cache if self.workspace_manager else None
        assembler = WorkspaceAssembler(store, cache=cache)
        # B-class member identity — written on member spawn / recovery.
        assembler.write_member_identity(
            team_name=team_name,
            member_name=member_name,
            member_desc=member_desc,
            member_prompt=member_prompt,
        )
