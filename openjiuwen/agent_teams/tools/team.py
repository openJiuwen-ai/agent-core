# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Agent Team Module

This module implements Agent Team which manages team members, tasks, and messages.
"""

import asyncio
import json
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    List,
    Optional,
)

if TYPE_CHECKING:
    from openjiuwen.agent_teams.fork import ForkContext
    from openjiuwen.agent_teams.meeting.coordinator import MeetingCoordinator
    from openjiuwen.agent_teams.models.allocator import Allocation
    from openjiuwen.agent_teams.organization.message_service import OrgMessageService
    from openjiuwen.agent_teams.organization.task_pool import OrgTaskManager
    from openjiuwen.agent_teams.schema.team import ModelPoolEntry
    from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager
    from openjiuwen.agent_teams.team_workspace.workspace_cache import WorkspaceCache
    from openjiuwen.agent_teams.tools.member_options import MemberAgentTemplate, MemberBuiltinModel

from openjiuwen.agent_teams._member_io import MemberPreparationCancelled, finish_member_io
from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.interaction.bridge_protocol import BridgeProtocolAdapter
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    MeetingStateChangedEvent,
    MemberCanceledEvent,
    MemberPausedEvent,
    MemberResumedEvent,
    MemberShutdownEvent,
    MemberSpawnedEvent,
    TeamCleanedEvent,
    TeamCreatedEvent,
    TeamTopic,
    ToolApprovalResultEvent,
)
from openjiuwen.agent_teams.schema.meeting import MeetingScope, MeetingStatus
from openjiuwen.agent_teams.schema.status import (
    MEMBER_SETTLED_STATUSES,
    ExecutionStatus,
    MemberMode,
    MemberStatus,
    TaskStatus,
    retire_target,
)
from openjiuwen.agent_teams.schema.team import (
    BridgeMailboxInjectMode,
    BridgeMemberSpec,
    ExternalCliAgentSpec,
    ExternalCliMemberSpec,
    MemberModelSwitchResult,
    MemberOpResult,
    MemberRosterEntry,
    TeamCompletionSnapshot,
    TeamMemberSpec,
    TeamRole,
)
from openjiuwen.agent_teams.tools.database import (
    TASK_TERMINAL_STATUSES,
    Team,
    TeamDatabase,
    TeamMember,
)
from openjiuwen.agent_teams.tools.message_manager import TeamMessageManager
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.single_agent.schema.agent_card import AgentCard


def _with_member_config(
    agent_template: Optional["MemberAgentTemplate"],
    member_config: Optional[ExternalCliAgentSpec],
) -> Optional["MemberAgentTemplate"]:
    """Store an external member's launch config inside its template record."""
    if member_config is None:
        return agent_template
    from openjiuwen.agent_teams.tools.member_options import MemberAgentTemplate

    record = agent_template or MemberAgentTemplate()
    return record.model_copy(update={"external_cli": member_config.model_dump(mode="json", by_alias=True)})


@dataclass
class CapabilityOverrides:
    """Runtime capability overrides for a single build_team call.

    Flags default to None, meaning "inherit the spec ceiling". Pass
    True/False to explicitly enable or disable the capability for this run.
    The dispatch mode is NOT overridable here — it is static spec
    configuration (F_62): prompts and tool shapes are assembled per mode at
    build time, so one team instance never changes mode at runtime.
    """

    enable_hitt: bool | None = None
    enable_bridge: bool | None = None
    enable_task_verification: bool | None = None


_MAX_RECENT_HOST_DELIVERIES = 1024


class TeamBackend:
    """Agent Team Manager

    This class manages an existing team and its members, tasks, and messages.

    Attributes:
        team_name: Team identifier
        member_name: Current member identifier
        is_leader: Whether current member is the leader
        db: Team database instance
        task_manager: Task manager instance
    """

    def __init__(
        self,
        team_name: str,
        member_name: str,
        is_leader: bool,
        db: TeamDatabase,
        messager: Messager,
        teammate_mode: MemberMode = MemberMode.BUILD_MODE,
        predefined_members: list[TeamMemberSpec] | None = None,
        model_config_allocator: Optional[Callable[[Optional[str]], Optional["Allocation"]]] = None,
        leader_allocation: Optional["Allocation"] = None,
        enable_hitt: bool = False,
        enable_bridge: bool = False,
        *,
        model_pool_provider: Callable[[], list["ModelPoolEntry"]] | None = None,
        current_model_name: str | None = None,
        current_model_provider: str | None = None,
        dispatch_mode: str = "autonomous",
        enable_task_verification: bool = False,
        enable_message_delivery_modes: bool = False,
        enable_member_messaging: bool = False,
        max_subtask_depth: int = 0,
        enable_fork: bool = False,
        leader_forkable: bool = True,
        enable_member_goal: bool = False,
        evolution_enabled: bool = True,
        member_workspace_prefix: bool = True,
        external_cli_agents: list[ExternalCliAgentSpec] | None = None,
        on_before_team_cleaned: Callable[[], Awaitable[None]] | None = None,
        on_team_cleaned: Callable[[], Awaitable[None]] | None = None,
        on_team_built: Callable[[], Awaitable[None]] | None = None,
        on_member_started: Callable[[str], Awaitable[None]] | None = None,
        on_member_restarted: Callable[[str], Awaitable[bool]] | None = None,
        on_member_stopped: Callable[[str], Awaitable[None]] | None = None,
        on_explicit_member_change: Callable[[str, dict, bool], Awaitable[None]] | None = None,
        validate_worktree_isolation: Callable[[str], Awaitable[None]] | None = None,
        plan_storage_dir: str | None = None,
        plan_id: str | None = None,
        leader_member_name: str | None = None,
        leader_prompt: str = "",
        org_task_manager: "OrgTaskManager | None" = None,
        org_message_service: "OrgMessageService | None" = None,
        organization_workspace_manager: Any | None = None,
        model_allocator: Any | None = None,
    ):
        """Initialize agent team manager.

        Args:
            team_name: Team identifier.
            member_name: Current member identifier.
            is_leader: Whether current member is the leader.
            db: TeamDatabase.
            messager: Messager instance for event publishing.
            teammate_mode: Default execution mode for spawned teammates.
            predefined_members: Pre-configured teammates to register
                during ``build_team``.
            model_config_allocator: Callback that returns the next
                ``Allocation`` for teammate allocation. Receives an
                optional ``model_name`` hint forwarded from the spawn
                site (predefined member spec or ``spawn_member`` tool
                argument); ``RoundRobinModelAllocator`` ignores the
                hint, ``ByModelNameAllocator`` requires it.
            leader_allocation: Pre-allocated ``Allocation`` for the
                leader member. Persisted on the leader's DB row in
                ``build_team`` as ``{model_name, model_index}`` so the
                assignment is auditable and survives full-restart
                recovery via positional lookup against the live pool.
            model_pool_provider: Returns the current team model pool for
                validating external CLI fallback choices. The callback keeps
                runtime pool updates visible without copying credentials into
                the backend.
            current_model_name: Name of the model currently driving this
                member, used to prioritize an allocatable fallback.
            current_model_provider: Provider of the current member model,
                used to derive its model API protocol.
            enable_hitt: Spec-level HITT capability ceiling. When
                False, every human-agent spawn path returns failure;
                when True, the runtime instance flag (mutated by
                ``build_team``) decides whether the capability is
                actually engaged.
            enable_bridge: Spec-level Bridge-Agent capability ceiling.
                Symmetric to ``enable_hitt`` for the bridge feature.
                When False, ``spawn_bridge_agent`` returns failure and
                predefined BRIDGE_AGENT members are skipped at
                ``build_team`` time.
            dispatch_mode: The team's dispatch mode, straight from
                ``TeamAgentSpec.dispatch_mode`` (F_62). Static configuration —
                identical on every member process; selects ``verify_task``'s
                verdict policy through the task manager.
            enable_task_verification: Spec-level "verification expected"
                ceiling (F_62); ``build_team`` may override the runtime
                instance flag, mirroring ``enable_hitt``.
            enable_member_messaging: Whether scheduled-dispatch members may
                message each other directly
                (``TeamAgentSpec.enable_member_messaging``, F_126). Static,
                no ``build_team`` override; the tool factory reads it to pick
                the member ``send_message`` variant.
            max_subtask_depth: How deep scheduled-dispatch members may split
                their task into subtasks (``TeamAgentSpec.max_subtask_depth``,
                F_128); ``0`` keeps ``create_task`` leader-only. Static, no
                ``build_team`` override.
            enable_fork: Spec-level context-inheritance capability gate
                (``TeamAgentSpec.enable_fork``). When False the
                ``checkpoint`` tool is not wired and ``spawn_teammate``
                carries neither the fork properties nor the fork prose.
                Unlike ``enable_hitt``, there is no ``build_team`` override:
                fork is an execution-time optimization, not a team-shape
                decision the leader gets to make per instance.
            leader_forkable: Whether the leader holds a local conversation
                a fork can inherit. False for a leader on a third-party
                harness (``LeaderSpec.cli_agent``): forks then have to name
                a native teammate as their ``fork_source``.
            external_cli_agents: Static launch configs for external CLI
                agents (``TeamAgentSpec.external_cli_agents``). The
                non-empty set of declared ``cli_agent`` names is the
                capability ceiling for external-CLI members:
                ``spawn_external_cli_agent`` rejects any ``cli_agent`` not
                declared here.
            on_before_team_cleaned: Optional async callback fired on the
                ``clean_team`` SUCCESS path before the team DB row is
                deleted. Use this for cleanup that still needs member rows
                and their metadata, such as session-scoped worktree finalize.
            on_team_cleaned: Optional async callback fired exactly once
                on the ``clean_team`` SUCCESS path. NOT fired on the early
                ``return False`` path (active members remain). The hosting
                ``TeamAgent`` wires this to ``_mark_team_cleaned`` so the
                leader's StreamController can end the round
                deterministically — the racy ``on_cleaned`` bus event is
                deliberately not relied on for the leader.
                The callback is invoked immediately after the team DB row
                is deleted, before best-effort cleanup and event publishing.
            on_team_built: Optional async callback fired exactly once after
                ``build_team`` creates the team row and initial members.
            on_member_started: Optional async callback that launches the agent
                process for one member name. Supplied by the hosting
                ``TeamAgent`` (leader side only) and consumed by
                ``autostart_unstarted``; leaving it None turns every
                auto-start into a no-op, which is what an external
                (out-of-process) backend wants — it has no process to spawn.
            on_member_restarted: Optional async callback that replaces a dead
                member runtime. Used after an atomic ERROR→RESTARTING claim.
            on_member_stopped: Optional async callback that removes a dead
                member's stale runtime handle after ERROR→SHUTDOWN settles.
            validate_worktree_isolation: Validate a member's worktree scope
                before its database row is created.
            leader_prompt: The leader's private prompt (``LeaderSpec.prompt``
                via ``ctx.prompt``). Persisted on the leader's DB row at
                ``build_team`` so cold-recovery — which rebuilds the leader
                context from the DB — restores the same private prompt. The
                public ``leader_desc`` is supplied separately by the
                ``build_team`` caller (LLM-filled tool arg).
        """
        self.team_name = team_name
        self.conversation_mode = "team"
        self.group_chat_spec = None
        self.group_session_id = ""
        self._group_conversation = None
        self.meeting: "MeetingCoordinator | None" = None
        self.meeting_enabled = False
        self.member_name = member_name
        self.is_leader = is_leader
        self.leader_member_name = str(leader_member_name or (member_name if is_leader else "")).strip()
        # B-class overlay: the backend does not hold its own cache —
        # ``workspace_cache`` delegates to the team workspace manager, which
        # owns the single resident instance attached at assembly.
        self._workspace_manager: "TeamWorkspaceManager | None" = None
        # Lazily-resolved leader name for members that were not handed one at
        # construction. The leader is fixed for a team's life, so the DB row is
        # queried once and cached. See ``resolve_leader_member_name``.
        self._leader_name_cache: str | None = None
        self.db = db
        self.messager = messager
        # Deferred publish window: while active (a list), the build-time
        # event publish sites collect (topic, message) pairs instead of
        # publishing immediately. Managed exclusively by ``build_team`` —
        # open only inside its deferred tail, so no failure path can leave
        # it latched open. A successful build hands its buffer to
        # ``_pending_build_events``; a failed build discards it (no team
        # row, nothing to notify).
        self._deferred_events: list[tuple[str, EventMessage]] | None = None
        # Build-time events waiting to be published once the leader's topic
        # subscriptions are up. Framework bootstrap builds the team before
        # the kernel has subscribed, and the message bus drops
        # subscriber-less publishes without replay. The buffer survives a
        # mid-``start`` failure on this backend instance: the next
        # ``start`` — recovery included — flushes whatever a previous run
        # left here. Cleared by ``flush_pending_build_events``.
        self._pending_build_events: list[tuple[str, EventMessage]] = []
        self.teammate_mode = teammate_mode
        self.predefined_members = predefined_members or []
        self._model_allocator = model_allocator
        self._allocate_model_config = model_config_allocator
        self._model_pool_provider = model_pool_provider
        self.current_model_name = str(current_model_name or "").strip() or None
        self.current_model_provider = str(current_model_provider or "").strip() or None
        self.leader_allocation = leader_allocation
        # Leader's private prompt (LeaderSpec.prompt via ctx.prompt). Persisted
        # on the leader's DB row at build_team so cold-recovery, which rebuilds
        # the leader context from the DB, restores the same private prompt.
        self._leader_prompt = leader_prompt
        # HITT capability ceiling (immutable, from spec) and the runtime
        # effective flag that ``build_team`` may downgrade. All human-agent
        # creation paths gate on ``_enable_hitt``; the spec ceiling is
        # consulted only when ``build_team(enable_hitt=True)`` tries to
        # enable beyond it.
        self._spec_enable_hitt: bool = enable_hitt
        self._enable_hitt: bool = enable_hitt
        # Bridge capability ceiling — symmetric to HITT. Predefined
        # BRIDGE_AGENT members are registered at ``build_team`` only
        # when ``_enable_bridge`` is True; ``spawn_bridge_agent`` gates
        # on the same flag for dynamic spawn.
        self._spec_enable_bridge: bool = enable_bridge
        self._enable_bridge: bool = enable_bridge
        # Dispatch mode (F_62): static spec configuration, identical on every
        # member process. Prompts and tool shapes are assembled per mode at
        # build time; nothing flips it at runtime.
        self.dispatch_mode: str = dispatch_mode
        # Verification expectation (F_62): spec ceiling + runtime effective
        # flag, mirroring the ``enable_hitt`` pattern.
        self._spec_enable_task_verification: bool = enable_task_verification
        self._enable_task_verification: bool = enable_task_verification
        # Peer messaging under scheduled dispatch (F_126): static spec gate,
        # read by the tool factory and the prompt builders.
        self.enable_message_delivery_modes = enable_message_delivery_modes
        self._enable_member_messaging: bool = enable_member_messaging
        # Member subtasks under scheduled dispatch (F_128): static spec gate
        # and depth ceiling in one value.
        self._max_subtask_depth: int = max_subtask_depth
        # Evolution-mechanism master switch (TeamAgentSpec.evolution_enabled),
        # immutable from spec: off means the write side never writes workspace
        # files and the manager carries no cache (the read side falls back to
        # framework / DB). No runtime override — unlike enable_hitt, build_team
        # cannot flip it.
        self._spec_evolution_enabled: bool = evolution_enabled
        # Dynamic-member workspace isolation switch (mirrors
        # ``TeamAgentSpec.member_workspace_prefix``). Spawn-time workspace
        # setup reads it so dynamic members get the same real-directory
        # shape (``team#member`` vs plain ``member``) as the in-process
        # ``prepare_member_workspace`` path.
        self._member_workspace_prefix: bool = member_workspace_prefix
        # True once build_team took over a team that already existed rather
        # than creating one, so the tool result can say which it was.
        self._team_taken_over: bool = False
        # True when this run restored a conversation that already contains the
        # build_team result -- a cold recovery. Set by
        # ``TeamAgent.recover_from_session``; see ``rejects_rebuild``.
        self._history_restored: bool = False
        # Fired once on the build_team / clean_team success paths so the
        # hosting TeamAgent can persist DB lifecycle state and latch
        # state.team_cleaned deterministically inside the leader's round.
        self._on_before_team_cleaned = on_before_team_cleaned
        self._on_team_cleaned = on_team_cleaned
        self._on_team_built = on_team_built
        # Spawns one member's agent process. The single injection point for
        # every auto-start path that goes through ``autostart_unstarted``.
        self._on_member_started = on_member_started
        self._on_member_restarted = on_member_restarted
        self._on_member_stopped = on_member_stopped
        self.on_explicit_member_change = on_explicit_member_change
        self._validate_worktree_isolation = validate_worktree_isolation

        self.task_manager = TeamTaskManager(
            self.team_name,
            member_name,
            self.db,
            messager,
            plans_dir=plan_storage_dir,
            team_plan_id=plan_id,
            leader_member_name=self.leader_member_name,
            dispatch_mode=dispatch_mode,
        )
        self.org_task_manager = org_task_manager
        self.org_message_service = org_message_service
        self.organization_workspace_manager = organization_workspace_manager
        self.organization_workspace_rail_key: tuple[str, str] | None = None
        # Per-human-agent callback fired by the leader's dispatcher when
        # a team-side message reaches the avatar — see
        # ``register_human_agent_inbound`` for the registration surface.
        # Holds raw callables (not wrapped) so the dispatcher can decide
        # async vs sync invocation at call time.
        self._human_agent_inbound_callbacks: dict[str, Any] = {}
        self._host_managed_inbound_callbacks: dict[str, Any] = {}
        self._host_deliveries_in_flight: set[tuple[str, str, str]] = set()
        self._recent_host_deliveries: dict[tuple[str, str, str], None] = {}
        # Bridge-agent registry. ``_bridge_member_specs`` indexes the
        # ``BridgeMemberSpec`` rows by member_name so the coordination
        # message handler can read ``mailbox_inject_mode`` /
        # ``protocol`` / ``adapter_config`` at deliver time without
        # re-walking the predefined list. Seeded from
        # ``predefined_members`` so restart paths reconstruct the
        # index without replaying spawn.
        self._bridge_member_specs: dict[str, BridgeMemberSpec] = {
            m.member_name: m for m in self.predefined_members if isinstance(m, BridgeMemberSpec)
        }
        # Concrete protocol adapter per bridge member. Phase-1 stays
        # empty; SDK injects via ``set_bridge_adapter`` when an adapter
        # implementation lands. ``None`` is allowed and means "no
        # adapter wired" — the auto-forward path then substitutes
        # ``REMOTE_UNAVAILABLE_SENTINEL`` so the bridge degrades to a
        # normal teammate.
        self._bridge_adapters: dict[str, BridgeProtocolAdapter] = {}
        # External-CLI member registry: member_name -> cli_agent backend name.
        # A member listed here is driven by an external backend instead of a
        # local DeepAgent. Runtime recovery restores this process-local index
        # from ``TeamMember.options["cli_agent"]``.
        self._external_cli_specs: dict[str, str] = {
            m.member_name: m.external_cli.cli_agent
            for m in self.predefined_members
            if isinstance(m, ExternalCliMemberSpec)
        }
        # Static per-CLI launch configs from the spec, keyed by cli_agent
        # name. The non-empty key set is the capability ceiling: spawning an
        # external-CLI member requires a matching config here. The spawn path
        # reads the matched config (command / cwd / mcp injection / env) to
        # launch the subprocess.
        self._external_cli_configs: dict[str, ExternalCliAgentSpec] = {
            c.cli_agent: c for c in (external_cli_agents or [])
        }
        self.message_manager = TeamMessageManager(
            self.team_name,
            member_name,
            self.db,
            messager,
        )

        # Filesystem paths to remove when the team is cleaned.
        # Populated by the hosting TeamAgent once the actual (possibly
        # user-customized) workspace / member-workspace directories are
        # resolved, so ``clean_team`` wipes the real locations instead of
        # only the default ones.
        self._cleanup_paths: set[str] = set()

        # Fork / checkpoint support. ``_enable_fork`` is the capability gate:
        # the tool factory reads it to decide whether ``checkpoint`` is wired
        # and whether the spawn tools expose fork properties at all,
        # so everything below stays dormant when fork is off.
        self._enable_fork: bool = enable_fork
        self._leader_forkable: bool = leader_forkable
        # Capability gate for the per-member goal switch on ``spawn_teammate``.
        self._enable_member_goal: bool = enable_member_goal
        self._pending_forks: dict[str, dict] = {}  # member_name → {fork, since, source}
        self._expert_fork_capture: Callable[[str], "ForkContext"] | None = None
        self._checkpoints: dict[str, dict] = {}  # name → {count, description, created_by}
        self._snapshot_length: Callable[[], int] | None = None
        self._store_checkpoint_fn: Callable[..., dict | None] | None = None
        self._checkpoint_list_fn: Callable[[], dict] | None = None
        # Leader-side hook switching a live external-CLI member's model; set by
        # the hosting TeamAgent (see ``set_member_model_fn``).
        self._member_model_fn: Callable[[str, "MemberBuiltinModel"], Awaitable[bool]] | None = None

        team_logger.info(f"AgentTeam manager initialized for {team_name}, member={member_name}")

    def get_model_pool(self) -> list["ModelPoolEntry"]:
        """Return a snapshot of the current team model pool."""
        if self._model_pool_provider is None:
            return []
        return list(self._model_pool_provider())

    def allocate_model(self, model_name=None, **kwargs):
        """Allocate through the current allocator (kept stable across updates)."""
        if self._model_allocator is not None:
            return self._model_allocator.allocate(model_name, **kwargs)
        if self._allocate_model_config is None:
            return None
        return self._allocate_model_config(model_name, **kwargs)

    def is_model_group_pool(self) -> bool:
        pool = self.get_model_pool()
        return bool(
            pool
            and len(pool) == 1
            and pool[0].model_name == "*"
            and pool[0].api_provider == "intelli_router"
            and isinstance((pool[0].metadata.get("client") or {}).get("intelli_router"), dict)
        )

    def model_group_label(self) -> str | None:
        """Name of the team's model group; ``None`` outside a model-group pool."""
        from openjiuwen.agent_teams.models.pool import model_group_label

        return model_group_label(self.get_model_pool())

    def update_model_allocator(self, allocator: Any | None) -> None:
        """Replace the allocator without rebuilding team tools."""
        self._model_allocator = allocator
        self._allocate_model_config = allocator.allocate if allocator is not None else None

    def list_cli_models(self, provider_filter=None) -> list[Any]:
        from openjiuwen.agent_teams.models.allocator import CliModelCatalog

        if isinstance(self._model_allocator, CliModelCatalog):
            return list(self._model_allocator.list_cli_models(provider_filter=provider_filter))
        return []

    def list_route_tags(self) -> list[str]:
        """Tags a model-group member can be pinned to (empty outside model groups)."""
        lister = getattr(self._model_allocator, "list_route_tags", None)
        return list(lister()) if callable(lister) else []

    def resolve_cli_models(self, model_name: str, provider_filter=None) -> list[Any]:
        from openjiuwen.agent_teams.models.allocator import CliModelCatalog

        if isinstance(self._model_allocator, CliModelCatalog):
            return list(self._model_allocator.resolve_cli_models(model_name, provider_filter=provider_filter))
        return []

    def register_cleanup_path(self, path: Optional[str]) -> None:
        """Register a filesystem path to remove on ``clean_team``.

        Accepts absolute directory paths. No-ops for empty or None input.
        Idempotent: the same path is only stored once.
        """
        if not path:
            return
        self._cleanup_paths.add(str(Path(path).expanduser()))

    # ------------------------------------------------------------------
    # Fork / checkpoint support
    # ------------------------------------------------------------------

    def fork_enabled(self) -> bool:
        """Whether context inheritance (fork) is open for this team.

        Straight from ``TeamAgentSpec.enable_fork`` — no ``build_team``
        override, unlike ``hitt_enabled`` / ``bridge_enabled``. Gates the
        checkpoint tools and the fork properties and prose on spawn tools.
        """
        return self._enable_fork

    def member_goal_enabled(self) -> bool:
        """Whether the team runs its members in goal mode.

        Straight from ``TeamAgentSpec.member_goal`` being set. Gates the
        ``goal`` property on ``spawn_teammate``: with member goal mode off
        there is nothing for a per-member switch to switch.
        """
        return self._enable_member_goal

    def leader_forkable(self) -> bool:
        """Whether the leader's own conversation can be a fork source.

        False for a leader on a third-party harness: it has no local
        conversation to snapshot, so a fork must name a native teammate.
        """
        return self._leader_forkable

    def fork_source_error(self, fork_source: str | None) -> str | None:
        """Return why *fork_source* cannot be forked from, or None when it can.

        Only a leader without a local conversation narrows the sources:
        an omitted source defaults to the leader, so it is rejected too.
        """
        if self._leader_forkable:
            return None
        source = str(fork_source or "").strip()
        if source and source != self.leader_member_name:
            return None
        return (
            "fork_source must name a native in-process teammate: the leader runs on a "
            "third-party harness and has no local conversation to inherit"
        )

    def set_expert_fork_capture(self, capture: Callable[[str], "ForkContext"]) -> None:
        """Wire the in-process leader's member context capture callback."""
        self._expert_fork_capture = capture

    def expert_fork_enabled(self) -> bool:
        """Return whether this backend can capture context for a new expert."""
        return self.fork_enabled() and self._expert_fork_capture is not None

    def capture_expert_fork(self, source: str) -> "ForkContext":
        """Capture the source context or raise when the source cannot be forked."""
        capture = self._expert_fork_capture
        if not self.fork_enabled() or capture is None:
            raise ValueError("Expert fork requires enable_fork=True and in-process member spawning")
        err = self.fork_source_error(source)
        if err:
            raise ValueError(err)
        return capture(source)

    def member_messaging_enabled(self) -> bool:
        """Whether scheduled-dispatch members may message each other directly.

        Straight from ``TeamAgentSpec.enable_member_messaging`` (F_126) and
        meaningful only under scheduled dispatch: autonomous members reach
        their peers regardless, so consumers combine it with the dispatch
        mode they were built for. Single gate signal for the member
        ``send_message`` variant and the messaging prose of the scheduled
        dispatch prompts.
        """
        return self._enable_member_messaging

    def subtask_depth_limit(self) -> int:
        """How deep scheduled-dispatch members may nest subtasks (``0`` = off).

        Straight from ``TeamAgentSpec.max_subtask_depth`` (F_128); the member
        ``create_task`` checks a split against it.
        """
        return self._max_subtask_depth

    def member_subtasks_enabled(self) -> bool:
        """Whether scheduled-dispatch members may split their task (F_128).

        Single gate signal for the member ``create_task``, the subtask prose
        of the scheduled dispatch prompts and the leader policy disclosure.
        Meaningful only under scheduled dispatch.
        """
        return self._max_subtask_depth > 0

    def bind_group_session(self, session_id: str) -> None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("Team runtime requires a nonempty session_id")
        if self._group_conversation is not None and self.group_session_id != session_id:
            raise ValueError("A group backend cannot switch sessions; stop and rebuild the team")
        if self.group_session_id != session_id:
            self.meeting = None
            self.meeting_enabled = False
        self.group_session_id = session_id

    def _meeting_session_id(self) -> str:
        if not self.group_session_id:
            raise_error(StatusCode.AGENT_TEAM_STATE_INVALID, reason="Bind the Team session before using meeting")
        return self.group_session_id

    def _meeting_scope(self, meeting_id: str) -> MeetingScope:
        if not isinstance(meeting_id, str) or not meeting_id.strip():
            raise_error(StatusCode.AGENT_TEAM_CONFIG_INVALID, reason="Meeting ID must be a nonempty string")
        return MeetingScope(self._meeting_session_id(), self.team_name, meeting_id)

    def _meeting_coordinator(self, scope: MeetingScope) -> "MeetingCoordinator":
        from openjiuwen.agent_teams.meeting.coordinator import MeetingCoordinator

        if self.meeting is None or self.meeting.scope != scope:
            self.meeting = MeetingCoordinator(
                self.db, scope, messager=self.messager, on_state_change=self._on_meeting_state_change,
            )
        return self.meeting

    async def enable_meeting(self, *, meeting_id: str | None = None) -> "MeetingCoordinator":
        """Create or resume the Team/session meeting without changing text delivery."""
        if not self.is_leader:
            raise_error(StatusCode.AGENT_TEAM_CONFIG_INVALID, reason="Only the Team leader may enable meeting")
        session_id = self._meeting_session_id()
        if meeting_id is not None:
            self._meeting_scope(meeting_id)
        await self.db.initialize()
        row = await self.db.meeting.enable_team_meeting(session_id, self.team_name, meeting_id=meeting_id)
        meeting = self._meeting_coordinator(self._meeting_scope(row.meeting_id))
        await self._on_meeting_state_change()
        await meeting.notify_queue_changed()
        return meeting

    async def _on_meeting_state_change(self) -> None:
        await self.get_meeting()
        if self.messager is not None:
            try:
                await self.messager.publish(
                    topic_id=TeamTopic.TEAM.build(self._meeting_session_id(), self.team_name),
                    message=EventMessage.from_event(MeetingStateChangedEvent(team_name=self.team_name)),
                )
            except Exception as exc:
                team_logger.warning("Meeting state wake failed for %s: %s", self.team_name, exc)

    async def get_meeting(self) -> "MeetingCoordinator | None":
        """Refresh the locally cached handle and enabled flag from the Team database."""
        session_id = self._meeting_session_id()
        await self.db.initialize()
        row = await self.db.meeting.get_team_meeting(session_id, self.team_name)
        if row is None:
            self.meeting = None
            self.meeting_enabled = False
            return None
        meeting = self._meeting_coordinator(self._meeting_scope(row.meeting_id))
        self.meeting_enabled = row.status == MeetingStatus.ACTIVE
        return meeting

    async def disable_meeting(self, *, meeting_id: str) -> bool:
        """Stop admitting or granting speech while retaining queued requests and any lease."""
        if not self.is_leader:
            raise_error(StatusCode.AGENT_TEAM_CONFIG_INVALID, reason="Only the Team leader may disable meeting")
        scope = self._meeting_scope(meeting_id)
        meeting = await self.get_meeting()
        if meeting is None or meeting.scope != scope:
            return False
        return await meeting.disable()

    async def close_meeting(self, *, meeting_id: str) -> bool:
        """Permanently close this meeting; the host remains responsible for stopping audio."""
        if not self.is_leader:
            raise_error(StatusCode.AGENT_TEAM_CONFIG_INVALID, reason="Only the Team leader may close meeting")
        scope = self._meeting_scope(meeting_id)
        meeting = await self.get_meeting()
        if meeting is None or meeting.scope != scope:
            return False
        return await meeting.close()

    async def group_conversation(self):
        if self._group_conversation is None:
            from openjiuwen.agent_teams.group_chat.conversation import GroupConversationLog

            workspace = getattr(self.group_chat_spec, "workspace", None)
            self._group_conversation = await asyncio.to_thread(
                GroupConversationLog,
                self.team_name,
                self.group_session_id,
                workspace_path=workspace.root_path if workspace else None,
            )
        return self._group_conversation

    async def append_group_message(self, sender, content, *, client_message_id, mentions=(), attachments=()):
        conversation = await self.group_conversation()
        from openjiuwen.agent_teams.group_chat.handler import post_message

        return await post_message(
            conversation,
            self.message_manager,
            sender,
            content,
            client_message_id=client_message_id,
            mentions=mentions,
            attachments=attachments,
        )

    async def notify_group_member(self, member_name: str, message_id: str, *, notification_id: str):
        """Ask a member to respond to a persisted public group message.

        The message and its mentions are left untouched. The notification is
        stored with its own consumption state, then the message's broadcast
        event is published again so the leader starts the member and the
        member reads the message as group input.

        Args:
            member_name: An agent member of this group; humans and
                host-managed identities cannot be notified.
            message_id: A persisted public group message not sent by the member.
            notification_id: Stable host-provided identity; repeats are no-ops.

        Returns:
            GroupNotificationResult. Stored does not mean read or answered.

        Raises:
            ValueError: The runtime is not a group chat, or the member, the
                message or the identity is not acceptable.
        """
        from openjiuwen.agent_teams.context import reset_session_id, set_session_id
        from openjiuwen.agent_teams.group_chat.handler import group_metadata
        from openjiuwen.agent_teams.schema.conversation import GroupNotificationResult
        from openjiuwen.agent_teams.schema.status import MEMBER_DEPARTED_STATUSES

        if self.conversation_mode != "group_chat":
            raise ValueError("Group notifications require a group chat runtime")
        for label, value in (("member_name", member_name), ("message_id", message_id),
                             ("notification_id", notification_id)):
            if not isinstance(value, str) or not value.strip() or len(value) > 255:
                raise ValueError(f"{label} must be a nonempty string of at most 255 characters")
        conversation = await self.group_conversation()
        token = set_session_id(conversation.session_id)
        try:
            await self.db.initialize()
            member = await self.db.member.get_member(member_name, self.team_name)
            if member is None or member.status in MEMBER_DEPARTED_STATUSES:
                raise ValueError(f"Unknown or departed group member: {member_name}")
            leader_name = await self.resolve_leader_member_name()
            if (
                member.role in ("passive_human", TeamRole.HOST_MANAGED.value, TeamRole.LEADER.value)
                or (leader_name and member_name == leader_name)
            ):
                raise ValueError(f"Member cannot be notified: {member_name}")
            message = await self.db.message.get_message(message_id)
            if message is None or not message.broadcast:
                raise ValueError("Not a public group message")
            if message.team_name != self.team_name or not group_metadata(message):
                raise ValueError("Not a public group message")
            if message.from_member_name == member_name:
                raise ValueError("A member cannot be notified of its own message")
            created = await self.db.message.create_group_notification(
                notification_id, self.team_name, member_name, message_id,
            )
            # A repeat publishes again so a lost event can be retried; consumed rows stay consumed.
            await self.message_manager.publish_broadcast(message_id, message.from_member_name)
            return GroupNotificationResult(created=created, duplicate=not created)
        finally:
            reset_session_id(token)

    def set_snapshot_length(self, fn) -> None:
        """Register the callback that returns this member's message count."""
        self._snapshot_length = fn

    def set_store_checkpoint_fn(self, fn) -> None:
        """Register the callback for persisting a named checkpoint.

        ``fn(name, count, *, description, created_by)`` — the record fields
        are passed through so the authoritative namespace can store them.
        """
        self._store_checkpoint_fn = fn

    def set_member_model_fn(self, fn: Callable[[str, "MemberBuiltinModel"], Awaitable[bool]]) -> None:
        """Register the hook that switches a running external-CLI member's model.

        ``fn(member_name, builtin_model)`` returns True when the member was
        running and switched now, False when it is not running (the persisted
        selection then applies at its next start).
        """
        self._member_model_fn = fn

    def set_checkpoint_list_fn(self, fn) -> None:
        """Register the callback returning the authoritative checkpoint mapping."""
        self._checkpoint_list_fn = fn

    def mark_fork_on_spawn(
        self,
        member: str,
        fork_value: bool | str,
        *,
        fork_source: str | None = None,
        fork_mode: str = "before",
        snapshot: "ForkContext | None" = None,
    ) -> None:
        """Queue fork intent, optionally with a context captured at registration."""
        self._pending_forks[member] = {
            "fork": fork_value,
            "since": None,
            "source": fork_source,
            "fork_mode": fork_mode,
        }
        if snapshot is not None:
            self._pending_forks[member]["snapshot"] = snapshot
            self._pending_forks[member]["session_id"] = get_session_id()
        team_logger.debug(
            "[fork] mark_fork_on_spawn: member=%s fork=%s source=%s fork_mode=%s team_name=%s pending_keys=%s",
            member,
            fork_value,
            fork_source,
            fork_mode,
            self.team_name,
            list(self._pending_forks.keys()),
        )

    def pending_fork_on_spawn(self, member: str) -> dict | None:
        """Read the fork state without losing it if startup fails and retries."""
        return self._pending_forks.get(member)

    def consume_fork_on_spawn(self, member: str) -> dict | None:
        """Remove and return a member's pending fork state."""
        result = self._pending_forks.pop(member, None)
        team_logger.debug(
            "[fork] consume_fork_on_spawn: member=%s found=%s remaining_pending=%s team_name=%s",
            member,
            result is not None,
            list(self._pending_forks.keys()),
            self.team_name,
        )
        return result

    def snapshot_context_length(self) -> int:
        if self._snapshot_length is not None:
            result = self._snapshot_length()
            team_logger.debug(
                "[fork] snapshot_context_length: member=%s len=%d",
                self.member_name,
                result,
            )
            return result
        team_logger.debug(
            "[fork] snapshot_context_length: member=%s NO callback",
            self.member_name,
        )
        return 0

    def store_checkpoint(
        self,
        name: str,
        count: int,
        *,
        description: str = "",
        created_by: str | None = None,
    ) -> dict | None:
        """Store a named checkpoint, or return the conflicting record.

        Checkpoint names are team-globally unique. Returns ``None`` on
        success; on a name conflict the existing record (with its
        ``created_by`` / ``description``) is returned so the caller can build
        an actionable error message.
        """
        team_logger.debug(
            "[fork] store_checkpoint: member=%s name=%s count=%d has_store_fn=%s",
            self.member_name,
            name,
            count,
            self._store_checkpoint_fn is not None,
        )
        created_by = created_by or self.member_name
        if self._store_checkpoint_fn is not None:
            return self._store_checkpoint_fn(name, count, description=description, created_by=created_by)
        existing = self._checkpoints.get(name)
        if existing is not None:
            return existing
        self._checkpoints[name] = {
            "count": count,
            "description": description or "",
            "created_by": created_by,
        }
        return None

    def get_checkpoints(self) -> dict[str, dict]:
        return {name: dict(record) for name, record in self._checkpoints.items()}

    def list_checkpoints(self) -> dict[str, dict]:
        """Return the authoritative checkpoint mapping for this team.

        Prefers the callback-wired namespace (the leader's in-memory dict,
        which in-process members write into); falls back to the local dict
        when no callback is wired.
        """
        if self._checkpoint_list_fn is not None:
            return {name: dict(record) for name, record in self._checkpoint_list_fn().items()}
        return self.get_checkpoints()

    async def publish_checkpoint_created(
        self,
        name: str,
        count: int,
        description: str = "",
    ) -> None:
        """Publish a ``CHECKPOINT_CREATED`` event so the leader can announce
        the snapshot name as a framework note.

        The event replaces a ``send_message`` notification: it carries only
        structured fields (name / count / creator / description) and is
        rendered on the leader side as a ``<team-event kind="checkpoint">``
        with an ``announcement-only`` note — no reply is prompted.
        """
        from openjiuwen.agent_teams.schema.events import CheckpointCreatedEvent

        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    CheckpointCreatedEvent(
                        team_name=self.team_name,
                        member_name=self.member_name,
                        name=name,
                        message_count=count,
                        description=description,
                    ),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - best-effort, never break the tool call
            team_logger.warning(
                "[checkpoint] failed to publish checkpoint_created event '%s': %s",
                name,
                exc,
            )

    # ------------------------------------------------------------------

    def _cleanup_member_workspace_links(self) -> None:
        """Detach member links and release dynamic real dirs (block C).

        Called before ``_remove_cleanup_paths``: a junction must never be
        descended by ``shutil.rmtree``, and the external dynamic real dirs
        under ``.agent_teams/`` would otherwise accumulate across team
        cleanups. Fail-soft: an ``OSError`` is logged and skipped.
        """
        try:
            from openjiuwen.agent_teams.team_workspace.binder import MemberWorkspaceBinder

            MemberWorkspaceBinder().cleanup_team(self.team_name)
        except OSError as exc:
            team_logger.error(f"Failed to clean member workspace links for {self.team_name}: {exc}")

    async def _remove_cleanup_paths(self) -> None:
        """Remove every registered cleanup path with ``shutil.rmtree``.

        Sorts paths by depth (deepest first) so that a parent directory
        and its descendants both get removed cleanly even if the caller
        registered overlapping entries.  A registered path that is a
        directory link (symlink / Windows junction) is unlinked only —
        ``shutil.rmtree`` would descend a junction and delete the target
        contents (a shared member workspace outside the team tree).
        Failures are logged and do not abort the overall cleanup.
        """
        if not self._cleanup_paths:
            return

        from openjiuwen.agent_teams.team_workspace.dir_links import (
            is_dir_link,
            remove_dir_link,
        )

        ordered = sorted(
            self._cleanup_paths,
            key=lambda p: len(Path(p).parts),
            reverse=True,
        )
        for raw in ordered:
            target = Path(raw)
            if is_dir_link(target):
                # Unlink only — never rmtree a link (junction descent would
                # delete the target's shared contents).
                try:
                    remove_dir_link(target)
                except OSError as exc:
                    team_logger.error(f"Failed to remove team directory link {target}: {exc}")
                    continue
                team_logger.info(f"Removed team directory link: {target}")
                continue
            if not await asyncio.to_thread(target.is_dir):
                continue
            try:
                await asyncio.to_thread(shutil.rmtree, str(target))
                team_logger.info(f"Removed team filesystem path: {target}")
            except Exception as e:
                team_logger.error(f"Failed to remove path {target}: {e}")

    async def spawn_member(
        self,
        member_name: str,
        display_name: str,
        agent_card: AgentCard,
        *,
        desc: Optional[str] = None,
        prompt: Optional[str] = None,
        status: MemberStatus = MemberStatus.UNSTARTED,
        execution_status: ExecutionStatus = ExecutionStatus.IDLE,
        mode: MemberMode = MemberMode.BUILD_MODE,
        allocation: Optional["Allocation"] = None,
        fallback_allocation: Optional["Allocation"] = None,
        role: TeamRole = TeamRole.TEAMMATE,
        isolation: Optional[str] = None,
        cli_agent: Optional[str] = None,
        builtin_model: Optional["MemberBuiltinModel"] = None,
        permissions_override: Optional[dict[str, str]] = None,
        lifetime: str | None = None,
        agent_template: Optional["MemberAgentTemplate"] = None,
        goal: Optional[bool] = None,
    ) -> MemberOpResult:
        """Create a team member record in the database.

        Only persists the member data — does NOT start the member.
        Call ``startup`` to launch all unstarted members.

        Args:
            member_name: Unique member identifier (semantic slug, e.g. "backend-dev-1").
            display_name: Human-readable display label for the member.
            agent_card: Agent card defining the agent.
            desc: Public member description.
            prompt: Startup instruction for the member.
            status: Initial member status.
            execution_status: Initial execution status.
            mode: Member mode (BUILD_MODE or PLAN_MODE).
            allocation: Pool allocation for this member; persisted as a
                ``{model_name, model_index}`` reference so credentials
                can refresh in-place via the live session pool. ``None``
                when the team is not configured with a pool, in which
                case the member uses its per-agent default model.
            fallback_allocation: Pool allocation reserved for an external CLI
                member when its native authentication is unavailable.
            role: ``TeamRole`` enum value persisted on the member row.
                Defaults to ``TEAMMATE`` for the ordinary teammate
                spawn paths; ``spawn_human_agent`` overrides with
                ``HUMAN_AGENT`` so the role survives cold recovery.
            cli_agent: External CLI backend name for external members.
                Persisted so stopped or cold-recovered teams can rebuild
                member runtime routing without relying on process memory.
            builtin_model: Built-in CLI model (and effort) an external CLI
                member runs on its own login; persisted so restarts and
                cold recovery launch the CLI on the same model.
            permissions_override: Flat ``{tool_name: level_string}`` dict
                from ``spawn_teammate.permissions``.  Only tightening
                rules are valid (see ``narrow_permissions``).  Persisted
                as JSON on the member row so it survives process restarts.
            lifetime: Retirement policy for a task-scoped member
                (``"shutdown"`` / ``"dormant"``, F_118). None = resident.
                Persisted in ``options`` so the scheduler's retirement scan
                and the member's own settle read the same fact.
            agent_template: Expert template the member is spawned from
                (``spawn_expert``): reference, version and the capability
                snapshot / external CLI config the member is rebuilt from.

        Returns:
            ``MemberOpResult`` describing the outcome. ``__bool__`` falls
            through to ``ok`` so legacy ``if await spawn_member(...): ...``
            patterns keep working.
        """
        existing = await self.db.member.get_member(member_name, self.team_name)
        if existing is not None:
            return MemberOpResult.fail(f"Member {member_name} already exists in team {self.team_name}")
        if isolation is not None and isolation != "worktree":
            return MemberOpResult.fail("Invalid isolation: expected 'worktree' or None")
        if isolation == "worktree":
            if self._validate_worktree_isolation is None:
                return MemberOpResult.fail(
                    "Team worktree isolation is unavailable: no worktree validator was configured",
                )
            try:
                await self._validate_worktree_isolation(member_name)
            except RuntimeError as exc:
                return MemberOpResult.fail(str(exc))

        if not await self.db.team.team_exists(self.team_name):
            return MemberOpResult.fail(f"Team {self.team_name} does not exist; call build_team first")

        from openjiuwen.agent_teams.tools.member_options import build_member_options

        options = build_member_options(
            model_ref=allocation.to_db_ref() if allocation is not None else None,
            fallback_model_ref=(fallback_allocation.to_db_ref() if fallback_allocation is not None else None),
            builtin_model=builtin_model,
            cli_agent=cli_agent,
            worktree_isolation=isolation,
            permissions_override=permissions_override,
            lifetime=lifetime,
            agent_template=agent_template,
            goal=goal,
        )

        # Resolve the latest identity from the evolvable md before writing the
        # db row. ``prepare_member_workspace`` builds the in-team root first
        # (link for dynamic/predefined, in-team real dir for external_cli/leader)
        # so the md write below lands through that path — ``write_member_identity``
        # only writes/protects the B-class md and primes the shared cache, never
        # creating the workspace directory. Idempotent: a leader whose root was
        # already built by its own ``setup_agent`` re-runs ``prepare_member_workspace``
        # harmlessly (binder reuse). With the evolution switch off (or no cache),
        # the spec baseline value stands and the db row is written unchanged.
        # This closes the first-roster race: by the time the leader renders the
        # roster, the cache already carries the evolved value and the db row is an
        # evolved-value snapshot, not the spec baseline.
        desc_to_write, prompt_to_write = desc, prompt
        if self._spec_evolution_enabled and self.workspace_cache is not None:
            from openjiuwen.agent_teams.team_workspace.binder import (
                prepare_member_workspace,
            )

            prepare_member_workspace(
                team_name=self.team_name,
                member_name=member_name,
                role=role,
                leader_member_name=self.leader_member_name,
                predefined_members={m.member_name for m in self.predefined_members},
                member_workspace_prefix=self._member_workspace_prefix,
            )
            from openjiuwen.agent_teams.team_workspace.assembler import WorkspaceAssembler

            resolved_desc, resolved_prompt = WorkspaceAssembler(cache=self.workspace_cache).write_member_identity(
                team_name=self.team_name,
                member_name=member_name,
                member_desc=desc,
                member_prompt=prompt,
            )
            if resolved_desc is not None:
                desc_to_write = resolved_desc
            if resolved_prompt is not None:
                prompt_to_write = resolved_prompt

        success = await self.db.member.create_member(
            member_name=member_name,
            team_name=self.team_name,
            display_name=display_name,
            agent_card=agent_card.model_dump_json(),
            status=status,
            role=role.value,
            desc=desc_to_write,
            execution_status=execution_status,
            mode=mode.value,
            prompt=prompt_to_write,
            options=options,
        )
        if not success:
            return MemberOpResult.fail(f"Database rejected create_member for {member_name} in team {self.team_name}")

        team_logger.info(f"Member {member_name} created successfully")
        return MemberOpResult.success()

    async def _spawn_and_publish(
        self,
        member_name: str,
        on_created: Callable[[str], Awaitable[None]],
    ) -> None:
        """Spawn a member agent and publish MemberSpawnedEvent.

        Shared helper for startup() and startup_member().
        Event publish failure is logged but does not raise.
        """
        await on_created(member_name)

        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MemberSpawnedEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                    ),
                ),
            )
            team_logger.debug("Member spawned event published: {}", member_name)
        except Exception as e:
            team_logger.error("Failed to publish member spawned event for {}: {}", member_name, e)

        team_logger.info("Member {} started", member_name)

    async def startup(
        self,
        on_created: Callable[[str], Awaitable[None]],
        *,
        include_idle_task_scoped: bool = False,
    ) -> list[str]:
        """Start all unstarted members that have something to do.

        Finds every member whose status is UNSTARTED and starts
        each via startup_member (which uses STARTING CAS guard).
        On spawn failure, startup_member rolls back STARTING→UNSTARTED
        and re-raises.

        A task-scoped member (``options.lifetime`` set) with no open task
        is left UNSTARTED: it exists only for its task, so starting it
        with an empty board just runs one idle round before the scheduler
        retires it — for ``lifetime="shutdown"`` for good, which strands
        any task the leader hands it later. It stays assignable; the
        scheduler's start handoff, or a message addressed to it
        (``wake_member``), brings it up when there is work. A broadcast
        addresses it too, so broadcast paths pass
        ``include_idle_task_scoped=True``.

        Args:
            on_created: Callback that receives a member_name and
                launches the corresponding agent process.
            include_idle_task_scoped: Also start task-scoped members that
                have no open task (the start is for a broadcast they must read).

        Returns:
            List of member_names that were started.
        """
        from openjiuwen.agent_teams.tools.member_options import get_member_lifetime

        unstarted = await self.db.member.get_team_members(self.team_name, status=MemberStatus.UNSTARTED)
        open_counts: dict[str, int] | None = None
        started: list[str] = []
        for member in unstarted:
            if not include_idle_task_scoped and get_member_lifetime(member) is not None:
                if open_counts is None:
                    open_counts = await self.task_manager.open_task_counts_by_assignee()
                if not open_counts.get(member.member_name):
                    team_logger.debug("Skip starting task-scoped member {} with no open task", member.member_name)
                    continue
            await self.startup_member(member.member_name, on_created)
            started.append(member.member_name)
        return started

    async def autostart_unstarted(self, *, include_idle_task_scoped: bool = False) -> list[str]:
        """Start every UNSTARTED member using the injected spawn callback.

        The shared entry point for the auto-start funnel: work that is about
        to be handed to a member — a message, a freshly created task — must
        not land on a member whose agent process was never launched. Callers
        state the intent ("make sure the roster is up") without each carrying
        its own spawn callback.

        Leader-only and callback-gated, so a teammate backend or an external
        out-of-process backend answers with an empty list instead of trying to
        spawn something it cannot own. Concurrency is still settled one level
        down by ``startup_member``'s UNSTARTED→STARTING CAS, which makes
        repeated calls idempotent: whoever gets there second finds nothing in
        UNSTARTED and does nothing.

        Args:
            include_idle_task_scoped: Passed to ``startup``; broadcast paths set
                it so task-scoped members with no open task still read the
                broadcast.

        Returns:
            The member names started by this call; empty when there was
            nothing to start or this backend does not own spawning.
        """
        if not self.is_leader or self._on_member_started is None:
            return []
        return await self.startup(
            on_created=self._on_member_started,
            include_idle_task_scoped=include_idle_task_scoped,
        )

    async def wake_member(self, member_name: str) -> bool:
        """Bring up one named member so the message just addressed to it gets read.

        The single-recipient counterpart of ``autostart_unstarted``, for mail
        the leader did not send itself (member to member, F_126): an UNSTARTED
        recipient is started, an ERROR / DORMANT one is recovered — the same
        rules the leader's own ``send_message`` applies to its direct
        recipients. A member that is already running is left alone after one
        status read, so the common case writes nothing.

        Leader-only; each branch is gated on its own callback — starting needs
        the spawn callback, recovering needs the restart callback. The status
        is read once and handed to the recovery step; the CAS in
        ``startup_member`` / ``_recover_from`` settles races with the other
        startup paths.

        Args:
            member_name: The recipient to bring up.

        Returns:
            True when this call started or recovered the member.
        """
        if not self.is_leader:
            return False
        status = await self.get_member_status(member_name)
        if status == MemberStatus.UNSTARTED.value:
            if self._on_member_started is None:
                return False
            return await self.startup_member(member_name, self._on_member_started)
        return await self._recover_from(member_name, status)

    async def startup_member(
        self,
        member_name: str,
        on_created: Callable[[str], Awaitable[None]],
    ) -> bool:
        """Start a single UNSTARTED member.

        Atomically transitions UNSTARTED→STARTING in DB first (CAS
        guard), then invokes on_created to spawn the agent. If the
        transition fails (member not found, not UNSTARTED, or already
        STARTING/READY), returns False immediately — a concurrent
        startup path already owns the spawn. If on_created raises,
        rolls back STARTING→UNSTARTED so the member can be retried.

        Args:
            member_name: The member to start.
            on_created: Callback that launches the agent process.

        Returns:
            True if the member was started, False otherwise.
        """
        transitioned = await self.db.member.try_transition_member_status(
            member_name,
            self.team_name,
            MemberStatus.UNSTARTED,
            MemberStatus.STARTING,
        )
        if not transitioned:
            return False

        try:
            await self._spawn_and_publish(member_name, on_created)
        except (Exception, MemberPreparationCancelled):
            await self._rollback_member_claim(member_name, MemberStatus.STARTING, MemberStatus.UNSTARTED)
            raise

        return True

    #: Statuses a single-recipient nudge may restart out of. ERROR is a
    #: failed runtime; DORMANT is a retired one whose row stayed on the
    #: roster (F_118). Both have no runtime and both come back only when
    #: someone names the member — never from a fan-out start or cold recovery.
    _RECOVERABLE_STATUSES = (MemberStatus.ERROR, MemberStatus.DORMANT)

    async def recover_member(self, member_name: str) -> bool:
        """Restart one failed or dormant member after atomically claiming it.

        Eligible source states are ``_RECOVERABLE_STATUSES``. The
        ``<source>→RESTARTING`` CAS prevents a direct message, scheduler
        handoff, and cold recovery from launching duplicate runtimes. A
        failed restart returns the member to the state it was claimed from
        so a later explicit nudge can try again.

        Args:
            member_name: The failed or dormant member to restart.

        Returns:
            True when this call restarted the member, otherwise False.
        """
        current = await self.db.member.get_member_status(self.team_name, member_name)
        return await self._recover_from(member_name, current)

    async def _rollback_member_claim(
        self, member_name: str, claimed: MemberStatus, source: MemberStatus,
    ) -> None:
        await finish_member_io(
            self.db.member.try_transition_member_status(member_name, self.team_name, claimed, source)
        )

    async def _recover_from(self, member_name: str, current: str | None) -> bool:
        """Claim ``member_name`` out of its already-read status ``current`` and restart it.

        Shared by ``recover_member`` and ``wake_member`` so a caller that has
        just read the status does not read it a second time. The CAS still
        guards against the status having moved since that read.
        """
        if not self.is_leader or self._on_member_restarted is None or current is None:
            return False
        try:
            source = MemberStatus(current)
        except ValueError:
            return False
        if source not in self._RECOVERABLE_STATUSES:
            return False

        transitioned = await self.db.member.try_transition_member_status(
            member_name,
            self.team_name,
            source,
            MemberStatus.RESTARTING,
        )
        if not transitioned:
            return False

        try:
            restarted = await self._on_member_restarted(member_name)
        except MemberPreparationCancelled:
            await self._rollback_member_claim(member_name, MemberStatus.RESTARTING, source)
            raise
        except Exception as exc:
            team_logger.error("Failed to recover member {}: {}", member_name, exc)
            restarted = False

        if not restarted:
            await self.db.member.try_transition_member_status(
                member_name,
                self.team_name,
                MemberStatus.RESTARTING,
                source,
            )
        return restarted

    async def approve_plan(
        self,
        plan_id: str,
        approved: bool = True,
        feedback: Optional[str] = None,
    ) -> bool:
        """Approve or reject a member's submitted task plan.

        Args:
            plan_id: Exact member plan submission identifier to review.
            approved: True to approve, False to reject
            feedback: Optional feedback message
        Returns:
            True if successful, False otherwise

        Example:
            success = team.approve_plan(
                plan_id="plan123",
                approved=True,
                feedback="Plan looks good"
            )
        """
        if not plan_id:
            team_logger.error("approve_plan requires plan_id")
            return False

        plan_record = self.task_manager.get_plan_record(plan_id)
        if not plan_record:
            team_logger.error("Plan %s not found", plan_id)
            return False
        member_name = str(plan_record.get("member_name") or "")
        task_id = str(plan_record.get("task_id") or "")
        if not member_name:
            team_logger.error("Plan %s has no member_name", plan_id)
            return False
        member_data = await self.db.member.get_member(member_name, self.team_name)
        if member_data is None:
            team_logger.error(f"Member {member_name} not found in team {self.team_name}")
            return False

        team_logger.info(
            "Approving plan for member {}: approved={}, task_id={}, plan_id={}, feedback={}",
            member_name,
            approved,
            task_id,
            plan_id,
            feedback,
        )
        result = await self.task_manager.approve_plan(
            plan_id=plan_id,
            approved=approved,
            feedback=feedback or "",
            leader_name=self.member_name,
        )
        if not result.ok:
            team_logger.error("Failed to approve/reject plan {}: {}", plan_id, result.reason)
            return False

        team_logger.info(
            "Plan approval state updated for member {}, approved={}, task_id={}",
            member_name,
            approved,
            task_id,
        )
        return True

    async def approve_tool(
        self,
        member_name: str,
        tool_call_id: str,
        approved: bool,
        feedback: Optional[str] = None,
        auto_confirm: bool = False,
    ) -> bool:
        """Approve or reject one interrupted teammate tool call."""
        if not isinstance(tool_call_id, str) or not tool_call_id.strip() or not isinstance(approved, bool):
            return False
        if feedback is None:
            feedback = ""
        if auto_confirm is None:
            auto_confirm = False
        if not isinstance(feedback, str) or not isinstance(auto_confirm, bool):
            return False
        member_data = await self.db.member.get_member(member_name, self.team_name)
        if member_data is None:
            team_logger.error(f"Member {member_name} not found in team {self.team_name}")
            return False

        # DB message (protocol=json): carries detailed approval data for
        # teammate to read when resuming from interrupt.  This is the
        # fallback delivery path if the pub-sub event is lost.
        approval_payload = json.dumps(
            {
                "type": "tool_approval_result",
                "tool_call_id": tool_call_id,
                "approved": approved,
                "feedback": feedback or "",
                "auto_confirm": auto_confirm,
            }
        )
        message_id = await self.message_manager.send_message(
            content=approval_payload,
            to_member_name=member_name,
            protocol="json",
            meta={"delivery_source": "system"},
        )
        if not message_id:
            team_logger.error("Failed to persist tool approval for {} / {}", member_name, tool_call_id)
            return False

        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    ToolApprovalResultEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                        tool_call_id=tool_call_id,
                        approved=approved,
                        feedback=feedback or "",
                        auto_confirm=auto_confirm,
                    )
                ),
            )
            team_logger.debug(
                "Tool approval result event published for member {}, tool_call_id={}",
                member_name,
                tool_call_id,
            )
        except Exception as e:
            team_logger.error(
                "Failed to publish tool approval result event for {} / {}: {}",
                member_name,
                tool_call_id,
                e,
            )

        team_logger.info(
            "Tool approval event sent to member {} for tool_call_id={}, approved={}, auto_confirm={}",
            member_name,
            tool_call_id,
            approved,
            auto_confirm,
        )
        return True

    async def notify_explicit_member_change(self, member_name: str, *, added: bool, force: bool = False) -> None:
        """Notify the host of a deliberate roster change after the backend operation."""
        callback = self.on_explicit_member_change
        if callback is None:
            return
        from openjiuwen.agent_teams.tools.member_options import get_member_agent_template

        try:
            member = await self.db.member.get_member(member_name, self.team_name)
            if member is None:
                return
            if not added and member.status != MemberStatus.SHUTDOWN.value:
                lifetime = await self.get_member_lifetime(member_name)
                if retire_target(lifetime, force=force) is MemberStatus.DORMANT:
                    return
            template = get_member_agent_template(member)
            ref = template.ref if template is not None else {}
            if ref and not added:
                for other in await self.db.member.get_team_members(self.team_name):
                    if (other.member_name == member_name or other.status in (
                        MemberStatus.SHUTDOWN.value, MemberStatus.SHUTDOWN_REQUESTED.value,
                    )):
                        continue
                    survivor = get_member_agent_template(other)
                    if survivor is not None and survivor.ref == ref:
                        return
            await callback(member_name, dict(ref), added)
        except Exception as exc:
            team_logger.warning("Host member change callback failed for {}: {}", member_name, type(exc).__name__)

    async def shutdown_member(self, member_name: str, force: bool = False) -> MemberOpResult:
        """Shutdown a member.

        Sends a shutdown request to member. Supports interrupting
        member's current execution.

        Team leader calls this to shutdown a member running in a separate process.
        This method:
        1. Updates member status in database (team management layer)
        2. Does NOT update execution_status (managed by member process internally)
        3. Publishes SHUTDOWN event for cross-process notification
        4. Member process receives event and handles its own shutdown sequence

        Args:
            member_name: Member identifier.
            force: Whether to force shutdown (bypass normal shutdown sequence).

        Returns:
            ``MemberOpResult`` describing the outcome. ``__bool__`` falls
            through to ``ok`` so legacy truthy call sites keep working.
        """
        # Check if member exists in database
        member_data = await self.db.member.get_member(member_name, self.team_name)
        if not member_data:
            return MemberOpResult.fail(f"Member {member_name} not found in team {self.team_name}")

        current_status = MemberStatus(member_data.status)

        # Check if already shutdown — idempotent success path
        if current_status == MemberStatus.SHUTDOWN or current_status == MemberStatus.SHUTDOWN_REQUESTED:
            team_logger.debug(
                f"Member {member_name} already shutdown"
                if current_status == MemberStatus.SHUTDOWN
                else f"Member {member_name} is shutting down"
            )
            return MemberOpResult.success()

        # Guard: reject shutdown of a live human agent who still holds active
        # tasks, unless force=True. Models sometimes confuse "cancel this
        # human's task" with "shutdown the human" — without this guard the
        # mistake silently succeeds and the tasks are orphaned.  Regular
        # teammates are intentionally not gated here: their shutdown is a
        # normal lifecycle operation and the leader already expects to
        # manage any leftover tasks afterwards.
        if not force and await self.is_live_human_agent(member_name):
            active_statuses = {
                TaskStatus.PLANNING.value,
                TaskStatus.IN_PROGRESS.value,
                TaskStatus.IN_REVIEW.value,
            }
            owned_tasks = await self.task_manager.get_tasks_by_assignee(member_name=member_name)
            active_tasks = [t for t in owned_tasks if t.status in active_statuses]
            if active_tasks:
                task_ids = ", ".join(t.task_id for t in active_tasks)
                return MemberOpResult.fail(
                    t(
                        "team.shutdown_human_active_tasks",
                        member_name=member_name,
                        count=str(len(active_tasks)),
                        task_ids=task_ids,
                    )
                )

        # ERROR means the member runtime has already failed and cannot consume
        # a mailbox request or shutdown event; DORMANT means it was retired and
        # has no runtime either (F_118). Settle both directly; the CAS also
        # arbitrates against a concurrent →RESTARTING recovery / wake claim.
        if current_status in self._RECOVERABLE_STATUSES:
            transitioned = await self.db.member.try_transition_member_status(
                member_name,
                self.team_name,
                current_status,
                MemberStatus.SHUTDOWN,
            )
            if not transitioned:
                return MemberOpResult.fail(f"Member {member_name} lifecycle changed while shutting down")
            if self._on_member_stopped is not None:
                try:
                    await self._on_member_stopped(member_name)
                except Exception as exc:
                    team_logger.warning("Failed to clean stale runtime for member {}: {}", member_name, exc)
            if current_status is MemberStatus.DORMANT:
                await self._publish_member_shutdown(member_name, force, MemberStatus.SHUTDOWN)
            team_logger.info("Shutdown {} member {} directly", current_status.value, member_name)
            return MemberOpResult.success()

        # Passive humans have no process to consume a MEMBER_SHUTDOWN event,
        # so the two-phase REQUESTED→SHUTDOWN dance would strand the row in
        # SHUTDOWN_REQUESTED (a non-settled status) forever. Land the
        # terminal state directly — READY→SHUTDOWN is a legal edge — and
        # still publish the shutdown event so rosters and observers refresh.
        # No shutdown notice message: the member is removed from the
        # reachable set the moment the status flips.
        if member_data.role == TeamRole.HOST_MANAGED.value or await self.is_passive_human(member_name):
            from openjiuwen.agent_teams.schema.status import (
                MEMBER_TRANSITIONS,
                is_valid_transition,
            )

            if not is_valid_transition(current_status, MemberStatus.SHUTDOWN, MEMBER_TRANSITIONS):
                return MemberOpResult.fail(
                    f"Member {member_name} cannot shut down from status '{current_status.value}'"
                )
            success = await self.db.member.update_member_status(
                member_name, self.team_name, MemberStatus.SHUTDOWN.value
            )
            if not success:
                return MemberOpResult.fail(f"Database rejected status update for member {member_name}")

            self._host_managed_inbound_callbacks.pop(member_name, None)
            await self._publish_member_shutdown(member_name, force, MemberStatus.SHUTDOWN)
            team_logger.info(f"Passive human member {member_name} shut down directly (no runtime to notify)")
            return MemberOpResult.success()

        # Validate state transition
        from openjiuwen.agent_teams.schema.status import (
            MEMBER_TRANSITIONS,
            is_valid_transition,
        )

        if not is_valid_transition(current_status, MemberStatus.SHUTDOWN_REQUESTED, MEMBER_TRANSITIONS):
            return MemberOpResult.fail(f"Member {member_name} cannot shut down from status '{current_status.value}'")

        team_logger.info(
            f"Shutting down member {member_name}: {current_status.value} -> {MemberStatus.SHUTDOWN_REQUESTED.value}"
            f" (force={force})"
        )

        # Update member status in database (team management layer)
        success = await self.db.member.update_member_status(
            member_name, self.team_name, MemberStatus.SHUTDOWN_REQUESTED.value
        )
        if not success:
            return MemberOpResult.fail(f"Database rejected status update for member {member_name}")

        # Note: execution_status is managed by member process internally
        # Team leader only sets member status and notifies member via message and event.
        # A dormant retirement gets no goodbye notice (F_118): the member settles
        # without a round, so the notice would only sit unread — and worse, it
        # would count as "unread input" and make the settle defer forever.
        lifetime = await self.get_member_lifetime(member_name)
        target_status = retire_target(lifetime, force=force)
        if target_status is MemberStatus.SHUTDOWN:
            msg_id = await self.message_manager.send_message(
                content=t("team.shutdown_request_content"),
                to_member_name=member_name,
                meta={"delivery_source": "system"},
            )
            if not msg_id:
                team_logger.warning(f"Failed to send shutdown request message to member {member_name}")

        # Publish shutdown event (for cross-process notification to member)
        await self._publish_member_shutdown(member_name, force, target_status)
        # Ownership of active tasks is intentionally left alone: a subsequent
        # leader reassign from a departed owner takes the directed-pending
        # path (pending + new assignee) so the replacement is not raced by the
        # claimable pool. Bare reset into the pool remains an explicit
        # leader/cancel_member choice when there is no designated replacement.
        team_logger.info(f"Shutdown request sent to member {member_name}")
        return MemberOpResult.success()

    async def _publish_member_shutdown(self, member_name: str, force: bool, target_status: MemberStatus) -> None:
        """Best-effort ``MemberShutdownEvent`` so rosters and observers refresh.

        Args:
            member_name: The retiring member.
            force: Whether the shutdown is forced.
            target_status: Settled status the retirement leads to (SHUTDOWN or
                DORMANT), so observers keep a dormant member on the roster.
        """
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MemberShutdownEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                        force=force,
                        target_status=target_status.value,
                    )
                ),
            )
            team_logger.debug(f"Member shutdown event published: {member_name}")
        except Exception as e:
            team_logger.error(f"Failed to publish member shutdown event for {member_name}: {e}")

    async def cancel_member(self, member_name: str) -> bool:
        """Cancel member execution

        Sends a cancellation request to a member who is
        currently executing.

        Args:
            member_name: Member identifier

        Returns:
            True if successful, False otherwise

        Example:
            success = team.cancel_member(member_name="member123")
        """
        # Check if member exists in database
        member_data = await self.db.member.get_member(member_name, self.team_name)
        if not member_data:
            team_logger.error(f"Member {member_name} not found in team {self.team_name}")
            return False

        current_status = MemberStatus(member_data.status)

        # Only send cancel event if member is busy
        if current_status != MemberStatus.BUSY:
            team_logger.info(
                f"Member {member_name} is not busy (status: {current_status.value}), no need to cancel execution"
            )
            return True

        team_logger.info(f"Cancelling execution for member {member_name}")

        # Reset all active (PLANNING / IN_PROGRESS / IN_REVIEW) tasks held by
        # this member back into the claimable pool.
        active_statuses = {
            TaskStatus.PLANNING.value,
            TaskStatus.IN_PROGRESS.value,
            TaskStatus.IN_REVIEW.value,
        }
        owned_tasks = await self.task_manager.get_tasks_by_assignee(member_name=member_name)
        reset_count = 0
        for task in owned_tasks:
            if task.status not in active_statuses:
                continue
            if await self.task_manager.reset(task.task_id):
                reset_count += 1
                team_logger.info(f"Reset task {task.task_id} from member {member_name}")

        if reset_count > 0:
            team_logger.info(f"Reset {reset_count} tasks from member {member_name}")

        success = await self.message_manager.send_message(
            content=t("team.cancel_request_content"), to_member_name=member_name,
            meta={"delivery_source": "system"},
        )
        if not success:
            team_logger.error(f"Failed to send cancel request message to member {member_name}")
            return False

        # Publish cancel event (for cross-process notification to member)
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(MemberCanceledEvent(team_name=self.team_name, member_name=member_name)),
            )
            team_logger.debug(f"Member canceled event published: {member_name}")
        except Exception as e:
            team_logger.error(f"Failed to publish member canceled event for {member_name}: {e}")

        team_logger.info(f"Cancel request sent to member {member_name}")
        return True

    async def _validate_member_round_control(self, member_name: str, action: str) -> MemberOpResult:
        """Validate the target before publishing a teammate-only control event."""
        from openjiuwen.agent_teams.schema.status import MEMBER_DEPARTED_STATUSES
        from openjiuwen.agent_teams.tools.member_options import get_member_cli_agent

        member_data = await self.db.member.get_member(member_name, self.team_name)
        if not member_data:
            return MemberOpResult.fail(f"Member {member_name} not found in team {self.team_name}")
        if get_member_cli_agent(member_data) or member_name in self._external_cli_specs:
            return MemberOpResult.fail(
                f"unsupported_runtime: external third-party member '{member_name}' does not support {action}"
            )
        if MemberStatus(member_data.status) in MEMBER_DEPARTED_STATUSES:
            return MemberOpResult.fail(f"Member {member_name} has departed")
        # Older teams may have persisted the leader with the default teammate role.
        if member_data.role == TeamRole.LEADER.value or member_name == await self.resolve_leader_member_name():
            return MemberOpResult.fail("unsupported_runtime: leader pause/resume requires team-level control")
        return MemberOpResult.success()

    async def pause_member(self, member_name: str, *, reason: str = "user_paused") -> MemberOpResult:
        """Pause a single native teammate's in-flight round without affecting peers."""
        validation = await self._validate_member_round_control(member_name, "pause")
        if not validation.ok:
            return validation

        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MemberPausedEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                        reason=reason,
                    )
                ),
            )
        except Exception as e:
            team_logger.error(f"Failed to publish member paused event for {member_name}: {e}")
            return MemberOpResult.fail(f"Failed to pause member {member_name}: {e}")
        return MemberOpResult.success()

    async def resume_member(self, member_name: str, *, query: Optional[str] = None) -> MemberOpResult:
        """Resume a single paused native teammate's round."""
        validation = await self._validate_member_round_control(member_name, "resume")
        if not validation.ok:
            return validation

        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MemberResumedEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                        query=query,
                    )
                ),
            )
        except Exception as e:
            team_logger.error(f"Failed to publish member resumed event for {member_name}: {e}")
            return MemberOpResult.fail(f"Failed to resume member {member_name}: {e}")
        return MemberOpResult.success()

    async def clean_team(self) -> bool:
        """Clean up team (Team.cleanup)

        When all team members are in SHUTDOWN status, remove team
        from team_info table (cascade delete will remove related records).
        Publishes TeamEvent.Cleaned.

        Returns:
            True if successful, False otherwise

        Example:
            success = team.clean_team()
        """
        try:
            if await self.owns_active_organization():
                team_logger.error(
                    "Cannot clean organization owner team {} before org_dissolve_organization succeeds",
                    self.team_name,
                )
                return False
        except Exception as exc:
            team_logger.warning(
                "Could not check organization ownership for {}: {}",
                self.team_name,
                exc,
            )
            return False

        # Check if all members are shutdown
        all_shutdown = True
        members = await self.db.member.get_team_members(self.team_name)
        for member_data in members:
            if member_data.member_name == self.member_name:
                continue
            if member_data.status != MemberStatus.SHUTDOWN.value:
                member_name = member_data.member_name
                team_logger.info(f"Member {member_name} is not shutdown (status: {member_data.status})")
                all_shutdown = False
                break

        if not all_shutdown:
            team_logger.error(f"Cannot clean team {self.team_name}: not all members are shutdown")
            return False

        if self._on_before_team_cleaned is not None:
            try:
                await self._on_before_team_cleaned()
            except Exception as e:
                team_logger.error(f"on_before_team_cleaned callback failed for team {self.team_name}: {e}")
                return False

        # Delete team from database
        await self.db.team.delete_team(self.team_name)
        self._pending_forks.clear()

        # Notify the hosting TeamAgent as soon as the DB row is gone so
        # the checkpoint mirrors the durable source of truth before any
        # best-effort filesystem cleanup or event publishing.
        if self._on_team_cleaned is not None:
            try:
                await self._on_team_cleaned()
            except Exception as e:
                team_logger.error(f"on_team_cleaned callback failed for team {self.team_name}: {e}")

        # Block C: detach member links and release the team's dynamic real
        # dirs under ``.agent_teams/`` before any rmtree — a junction must
        # never be descended, and the external dirs must not accumulate.
        self._cleanup_member_workspace_links()

        # Remove registered filesystem paths for the team.  TeamAgent
        # registers actual resolved workspace/output paths, not the whole
        # team_home parent: team_home contains per-session state such as
        # session-scoped worktrees, and deleting the parent would cross
        # session boundaries.  ``shutil.rmtree`` does not follow symlinks,
        # so independent member workspaces linked in from
        # ``~/.openjiuwen/{member_name}_workspace/`` are preserved.
        await self._remove_cleanup_paths()

        # Publish team cleaned event
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(TeamCleanedEvent(team_name=self.team_name)),
            )
            team_logger.debug(f"Team cleaned event published: {self.team_name}")
        except Exception as e:
            team_logger.error(f"Failed to publish team cleaned event for {self.team_name}: {e}")

        team_logger.info(f"Team {self.team_name} cleaned successfully")

        return True

    async def owns_active_organization(self) -> bool:
        """Return whether this Team is the owner of a persisted organization."""

        manager = self.org_task_manager
        if manager is None:
            return False
        organization = await manager.get_organization()
        return organization is not None and organization.owner_team_id == self.team_name

    async def force_clean_team(self, shutdown_members: bool = True) -> bool:
        """Force cleanup for the current session's team state.

        Unlike ``clean_team()``, this method does not wait for every
        member to reach SHUTDOWN. It can be used during session
        switching to aggressively discard the old team's runtime and
        persisted session data.
        """
        if shutdown_members:
            members = await self.db.member.get_team_members(self.team_name)
            for member_data in members:
                if member_data.member_name == self.member_name:
                    continue
                try:
                    await self.shutdown_member(member_data.member_name, force=True)
                except Exception as e:
                    team_logger.warning(
                        "Failed to request shutdown for member {} during force cleanup: {}",
                        member_data.member_name,
                        e,
                    )

        success = await self.db.force_delete_team_session(self.team_name)

        try:
            self._cleanup_member_workspace_links()
            await self._remove_cleanup_paths()
        except Exception as e:
            team_logger.error("Failed to remove cleanup paths for {}: {}", self.team_name, e)
            success = False

        if success:
            team_logger.info(f"Team {self.team_name} force cleaned successfully")
        return success

    async def get_member(self, member_name: str) -> Optional[TeamMember]:
        """Get a member by ID

        Args:
            member_name: Member identifier

        Returns:
            TeamMember info or None
        """
        member = await self.db.member.get_member(member_name, self.team_name)
        return self._overlay_member(member)

    @property
    def workspace_cache(self) -> "WorkspaceCache | None":
        """The resident per-team evolvable-workspace cache (A/B/C classes).

        Delegates to the team workspace manager — the manager owns
        the single resident instance attached at assembly. ``None`` until
        assembly attaches a cache to the manager. Assembly points (rail
        factories, tool factory) read it to bind loader closures; the B-class
        overlay reads it on ``get_member`` / ``list_members`` /
        ``get_team_info``.
        """
        if self._workspace_manager is None:
            return None
        return self._workspace_manager.workspace_cache

    def attach_workspace_manager(self, manager: "TeamWorkspaceManager | None") -> None:
        """Point backend cache reads at the team workspace manager.

        Assembly-time, once: the manager owns the resident ``WorkspaceCache``
        (single source of truth); the backend only holds the manager
        reference, so A/B-class reads always see the same instance every other
        consumer uses. ``display_name`` never rides the overlay — it is not
        file-evolvable and always falls back to the DB column.
        """
        self._workspace_manager = manager

    def _write_team_identity(self, team_name: str, team_desc: Optional[str]) -> None:
        """Write the team-level identity files (team_card.md, team_prompt.md).

        Called right after the team DB row is created (``build_team``) or
        taken over (``_reattach_team``): the ``desc`` value comes from that
        row. ``team_prompt`` is a write-only column today (``build_team`` has
        no prompt argument), so None is passed and ``write_team_prompt(None)``
        is a no-op. Idempotent and evolution-safe (``_evolved_body``).

        Skipped when the evolution mechanism is off
        (``_spec_evolution_enabled`` is False) — no file is written and no
        cache is primed.
        """
        if not self._spec_evolution_enabled:
            return
        from openjiuwen.agent_teams.team_workspace.assembler import WorkspaceAssembler

        WorkspaceAssembler(cache=self.workspace_cache).write_team_identity(
            team_name=team_name,
            team_desc=team_desc,
            team_prompt=None,
        )

    def _overlay_member(self, member: Optional[TeamMember]) -> Optional[TeamMember]:
        """Overlay evolved B-class file values onto a member row in place."""
        if member is None or self.workspace_cache is None:
            return member
        desc = self.workspace_cache.get_member_field(member.member_name, "desc")
        if desc is not None:
            member.desc = desc
        prompt = self.workspace_cache.get_member_field(member.member_name, "prompt")
        if prompt is not None:
            member.prompt = prompt
        return member

    async def member_exists(self, member_name: str) -> bool:
        """Check whether a member exists without loading its full row.

        For callers that only need presence (recipient validation, roster
        membership tests). Avoids ``get_member`` pulling ``agent_card`` /
        ``prompt`` / ``options`` just to test for ``None``.

        Args:
            member_name: Member identifier.

        Returns:
            True when the member exists in this team.
        """
        return await self.db.member.member_exists(member_name, self.team_name)

    async def resolve_leader_member_name(self) -> str:
        """Return the team's leader member_name, from the DB row when needed.

        The leader is a persistent property of the team — ``build_team`` writes
        it to the ``team_info`` row — so it is the single source of truth and
        does not need threading through spawn / descriptor plumbing. A leader
        (or a backend handed the name at construction) already knows it and
        skips the query; a plain member resolves it from the row and caches the
        result, since the leader never changes for the life of a team.

        Returns:
            The leader member_name, or ``""`` when the team row is absent.
        """
        if self.leader_member_name:
            return self.leader_member_name
        if self._leader_name_cache is None:
            team = await self.db.team.get_team(self.team_name)
            self._leader_name_cache = (team.leader_member_name if team else "") or ""
        return self._leader_name_cache

    async def list_members(self) -> List[TeamMember]:
        """List all team members

        Returns:
            List of TeamMember info
        """
        members = await self.db.member.get_team_members(self.team_name)
        return [self._overlay_member(m) for m in members if m.member_name != self.member_name]

    async def list_member_roster(self) -> List[MemberRosterEntry]:
        """List the roster (name / display name / status) excluding self.

        Backs the ``list_members`` tool. Uses a narrow column projection
        (``member.get_member_roster``) instead of loading full
        ``TeamMember`` rows, since the roster view only needs these three
        fields — avoids pulling every member's ``agent_card`` / ``prompt`` /
        ``options`` out of the DB on each call.

        Returns:
            One ``MemberRosterEntry`` per member, the calling member removed.
        """
        rows = await self.db.member.get_member_roster(self.team_name)
        return [
            MemberRosterEntry(member_name=name, display_name=display_name, status=status)
            for name, display_name, status in rows
            if name != self.member_name
        ]

    async def get_team_info(self) -> Optional[Team]:
        """Get team information

        Returns:
            Team information
        """
        team = await self.db.team.get_team(self.team_name)
        if team is not None and self.workspace_cache is not None:
            desc = self.workspace_cache.get_team_field("desc")
            if desc is not None:
                team.desc = desc
            prompt = self.workspace_cache.get_team_field("prompt")
            if prompt is not None:
                team.prompt = prompt
        return team

    async def is_team_completed(self) -> Optional[TeamCompletionSnapshot]:
        """Evaluate whether the whole team has reached a completed state.

        Returns a snapshot only when all three conditions hold at once,
        checked in order task -> member -> message:
            1. At least one task exists and every task is terminal
               (``TASK_TERMINAL_STATUSES``).
            2. Every member -- including the leader -- is in a settled
               status (``MEMBER_SETTLED_STATUSES``).
            3. No message is left unread by any member, broadcasts
               included. Completion is judged strictly: any undelivered
               message -- direct or fan-out broadcast -- blocks the team
               from concluding. In group mode, only explicitly mentioned
               broadcasts count as pending input.

        Read-only; safe to call repeatedly. Queries the member DAO directly
        so the leader itself is part of the roster check (``list_members``
        excludes the calling member).

        Returns:
            A ``TeamCompletionSnapshot`` when the team is complete,
            otherwise ``None``.
        """
        snapshot = await self.settled_completion_snapshot()
        if snapshot is None or await self.message_manager.has_unread_messages(include_broadcast=True):
            return None
        return snapshot

    async def settled_completion_snapshot(self) -> TeamCompletionSnapshot | None:
        """Report settled tasks and members before checking pending mail."""
        tasks = await self.task_manager.list_tasks()
        if not tasks:
            return None
        if any(task.status not in TASK_TERMINAL_STATUSES for task in tasks):
            return None

        members = await self.db.member.get_team_members(self.team_name)
        if not members:
            return None
        if any(member.status not in MEMBER_SETTLED_STATUSES for member in members):
            return None

        return TeamCompletionSnapshot(
            member_count=len(members), task_count=len(tasks),
            task_outcomes=tuple((getattr(task, "updated_at", 0) or 0, task.status) for task in tasks),
        )

    async def get_team_updated_at(self) -> int:
        """Probe ``max(team_info.updated_at, md updated_at)`` for change detection.

        Cheap single-column SELECT overlaid with the team-level
        ``team_card.md`` / ``team_prompt.md`` mtime (resident cache) so a
        hand-evolved team_card (``updated_at`` advanced) re-delivers the team
        info block without a DB mutation. Mirrors
        :meth:`get_members_max_updated_at`'s md overlay; the DB column is
        still the floor — a ``build_team`` / team mutation advances it on its
        own. When the evolution mechanism is off (no cache), the overlay is
        skipped and this is the plain DB column.

        Returns:
            Last update timestamp (ms), or ``0`` when missing.
        """
        db_ts = await self.db.team.get_team_updated_at(self.team_name)
        cache = self.workspace_cache
        if cache is None:
            return db_ts
        md_max = max(
            cache.get_team_updated_at("desc"),
            cache.get_team_updated_at("prompt"),
        )
        return max(db_ts, md_max)

    async def get_team_updated_at_state(self) -> tuple[int, bool]:
        """Probe the team_card ``updated_at`` plus its presence flag.

        Counterpart of :meth:`get_team_updated_at` narrowed to the team_card
        md file (the only team B-class file whose body enters the team-info
        block; ``team_prompt`` is a write-only placeholder whose body never
        renders). Also surfaces whether the frontmatter carried an explicit
        ``updated_at`` integer so the team-info re-announce path can treat
        ``present=False`` (a blank field — the evolution party edited the
        ``team_card.md`` body without stamping it) as an explicit "must
        update" signal, symmetric with :meth:`get_member_updated_at_state`.

        When the cache is absent (evolution off / single-agent) the md probe
        has nothing to read, so the DB column is probed instead and surfaced
        with ``present=True``: the team-info re-announce path then compares
        the DB timestamp wall-clock (a ``build_team`` / team mutation moves
        it and re-delivers), preserving the pre-evolution behaviour. Evolution
        on stays md-only (the DB column is shadowed by ``get_team_info``'s md
        overlay, so a DB-only change shows nothing new to announce).

        Returns:
            ``(updated_at_ms, present)`` — ``(db_ts, True)`` when the cache is
            absent (evolution off; DB column drives the probe), the md pair
            otherwise.
        """
        cache = self.workspace_cache
        if cache is None:
            db_ts = await self.db.team.get_team_updated_at(self.team_name)
            return (db_ts, True)
        return cache.get_team_updated_at_state("desc")

    async def stamp_team_card_updated_at(self, ts: int) -> None:
        """Stamp ``ts`` into ``team_card.md``'s ``updated_at`` (meta only).

        Thin forward to the workspace cache, which owns all md-file IO. Called
        by the team-info re-announce path right after a "must update" decision
        so the comparison baseline and the file's ``updated_at`` share one
        timestamp (next probe is stable, no re-fire). No-op when the cache is
        absent (evolution off / single-agent). Symmetric with
        :meth:`stamp_member_prompt_updated_at`.
        """
        cache = self.workspace_cache
        if cache is None:
            return
        cache.stamp_team_updated_at("desc", ts)

    async def get_member_updated_at(self, member_name: str, field: str) -> int:
        """Probe one member's md ``updated_at`` for change detection.

        The identity body's prompt mtime probe. The md ``updated_at`` is the
        frontmatter field that moves when the member's ``member_prompt.md``
        (or ``card.md``) is re-written — the evolution party's hand-edit. It
        reads from the resident workspace cache, so the probe never touches
        disk on a warmed cache and ``0`` means "no md file / evolution off".
        Single-member single-field counterpart of
        :meth:`get_members_max_updated_at` (which is the team-wide MAX the
        roster probe uses). ``field`` is ``"desc"`` or ``"prompt"``.

        Returns:
            Last md update timestamp (ms), or ``0`` when the cache is absent
            or the md file is missing.
        """
        cache = self.workspace_cache
        if cache is None:
            return 0
        return cache.get_member_updated_at(member_name, field)

    async def get_member_updated_at_state(self, member_name: str, field: str) -> tuple[int, bool]:
        """Probe one member's md ``updated_at`` plus its presence flag.

        Counterpart of :meth:`get_member_updated_at` that also returns whether
        the frontmatter carried an explicit ``updated_at`` integer. The
        identity-body re-announce path treats ``present=False`` (a blank
        field) as an explicit "must update" signal distinct from a missing
        file's ``(0, True)``. ``field`` is ``"desc"`` or ``"prompt"``.

        Returns:
            ``(updated_at_ms, present)`` — ``(0, True)`` when the cache is
            absent or the md file is missing (no "must update" signal).
        """
        cache = self.workspace_cache
        if cache is None:
            return (0, True)
        return cache.get_member_updated_at_state(member_name, field)

    async def stamp_member_prompt_updated_at(self, member_name: str, ts: int) -> None:
        """Stamp ``ts`` into ``member_prompt.md``'s ``updated_at`` (meta only).

        Thin forward to the workspace cache, which owns all md-file IO. Called
        by the identity-body re-announce path right after a "must update"
        decision so the comparison baseline and the file's ``updated_at``
        share one timestamp (next probe is stable, no re-fire). No-op when
        the cache is absent (evolution off / single-agent).
        """
        cache = self.workspace_cache
        if cache is None:
            return
        cache.stamp_member_prompt_updated_at(member_name, ts)

    async def get_members_max_updated_at(self) -> int:
        """Probe ``max(DB updated_at, max(md updated_at))`` for the team.

        The roster re-delivery probe. DB ``updated_at`` moves on roster
        mutations (member added / removed); the md ``updated_at`` moves when
        a member's ``card.md`` / ``member_prompt.md`` (or team-level
        ``team_card.md`` / ``team_prompt.md``) is written at spawn — which
        for predefined members happens *after* their DB row (build_team
        writes the row, the symlink + identity write happens later during
        spawn). Overlaying the md value lets the probe advance past the DB
        timestamp so the roster is re-delivered with the evolved desc.

        md files are read once per file via the resident cache (lazy first
        read, dict hit after); the probe never touches the disk on a warmed
        cache. When the evolution mechanism is off (no cache), the overlay
        is skipped — there are no md files to read.

        Returns:
            Largest timestamp (ms), or ``0`` when no members exist.
        """
        db_max = await self.db.member.get_members_max_updated_at(self.team_name)
        cache = self.workspace_cache
        if cache is None:
            return db_max
        md_max = 0
        rows = await self.db.member.get_member_roster(self.team_name)
        for name, _display, _status in rows:
            md_max = max(
                md_max,
                cache.get_member_updated_at(name, "desc"),
                cache.get_member_updated_at(name, "prompt"),
            )
        md_max = max(
            md_max,
            cache.get_team_updated_at("desc"),
            cache.get_team_updated_at("prompt"),
        )
        return max(db_max, md_max)

    async def cancel_task(self, task_id: str) -> bool:
        """Cancel a task and notify assignee if claimed

        Cancels a task in the team. If the task has been claimed by a member,
        sends a notification message to the assignee.

        Args:
            task_id: Task identifier

        Returns:
            True if successful, False otherwise

        Example:
            success = team.cancel_task(task_id="task123")
        """
        # Get task information before cancellation
        task = await self.task_manager.get(task_id)
        if not task:
            team_logger.error(f"Task {task_id} not found")
            return False

        # Check if task is already cancelled
        if task.status == TaskStatus.CANCELLED.value:
            team_logger.info(f"Task {task_id} is already cancelled")
            return True

        # Cancel the task
        cancelled_task = await self.task_manager.cancel(task_id)
        if not cancelled_task:
            team_logger.error(f"Failed to cancel task {task_id}")
            return False

        # Send notification message to assignee if task was claimed
        if task.assignee:
            content = f"Task '{task.title}' (ID: {task_id}) has been cancelled by the team leader."
            success = await self.message_manager.send_message(
                content=content,
                to_member_name=task.assignee,
                meta={"delivery_source": "system"},
            )
            if not success:
                team_logger.warning(f"Failed to send cancellation notification to assignee {task.assignee}")
            else:
                team_logger.info(f"Cancellation notification sent to assignee {task.assignee}")

        team_logger.info(f"Task {task_id} cancelled successfully")
        return True

    async def cancel_all_tasks(
        self,
        skip_assignees: Optional[set[str]] = None,
    ) -> int:
        """Cancel all tasks in team atomically

        Cancels all non-cancelled and non-completed tasks in a single transaction.
        After cancellation, sends a broadcast message to all team members.

        The cancel operation is atomic at the database level via task_manager.cancel_all_tasks().

        Args:
            skip_assignees: Member names whose claimed tasks must NOT be
                cancelled. Used to honor HITT's "human_agent-locked"
                guarantee even during batch cancels.

        Returns:
            Number of tasks cancelled

        Example:
            count = await team.cancel_all_tasks()
            # count = 5
        """
        # Cancel all tasks atomically
        cancelled_tasks = await self.task_manager.cancel_all_tasks(
            skip_assignees=skip_assignees,
        )

        if not cancelled_tasks:
            team_logger.info(f"No tasks to cancel in team {self.team_name}")
            return 0

        # Send broadcast message to all team members
        broadcast_content = f"All tasks ({len(cancelled_tasks)}) have been cancelled by team leader."
        await self.message_manager.broadcast_message(content=broadcast_content)

        team_logger.info(f"Cancelled {len(cancelled_tasks)} tasks in team {self.team_name}")
        return len(cancelled_tasks)

    async def _reattach_team(self, existing: Any) -> None:
        """Take over a team that already exists instead of creating one.

        Reached when the leader calls ``build_team`` against a team whose row is
        already in the static table — in practice a fresh session inheriting a
        running team (``NEW_TEAM_IN_SESSION``). The row, the roster and the
        members' own configuration are all standing facts by then — the
        teammates are re-spawned from that roster by ``recover_team``, not from
        anything decided here — so this path writes no rows and re-registers
        nobody.

        **The capability arguments of this call do not apply.** The team was
        configured when it was built, its members already run under that
        configuration, and its tasks may already be shaped by it (reviewers on a
        verify-gated board). So the effective verification flag is read back off
        the row rather than recomputed, and the leader learns what it actually
        got from the tool result — the same way it learns a narrowed ceiling on
        the create path.

        ``on_team_built`` still fires: the checkpoint of *this* session has to
        record that the team DB row exists, or a later run would dispatch on a
        state that does not match the database. No ``TeamCreated`` event is
        published — nothing was created, and members that acted on it would be
        reacting to an event about a team they are already part of.

        Args:
            existing: The team row read from the static table.
        """
        self._enable_task_verification = bool(existing.enable_task_verification)
        self._team_taken_over = True
        team_logger.info(
            "Team %s already exists; taking it over (task_verification=%s)",
            self.team_name,
            self._enable_task_verification,
        )

        # The team row already exists — write its identity files (idempotent:
        # evolved files are never overwritten). ``desc`` lives on the row;
        # ``prompt`` is the write-only column.
        self._write_team_identity(self.team_name, getattr(existing, "desc", None))

        if self._on_team_built is not None:
            try:
                await self._on_team_built()
            except Exception as e:
                team_logger.error(f"on_team_built callback failed for team {self.team_name}: {e}")

    async def build_team(
        self,
        display_name: str,
        desc: str,
        leader_display_name: str,
        leader_desc: str,
        overrides: Optional[CapabilityOverrides] = None,
        *,
        defer_event_publish: bool = False,
    ):
        """Create a team and register the leader as a member.

        Creates team in database, writes the leader into the member table,
        then publishes TeamEvent.Created.

        **Idempotent against an existing team**: when the row is already there
        the call takes the team over (see :meth:`_reattach_team`) instead of
        failing, because this is also the one call that hands the leader its
        collaboration policy — and a leader inheriting a team needs that policy
        at least as much as one that just built it.

        Args:
            display_name: Human-readable team label.
            desc: Team goal, scope, and directives.
            leader_display_name: Human-readable display label for the leader member.
            leader_desc: Public description of the leader member (shown in
                peers' roster; the private prompt is passed via the
                ``leader_prompt`` constructor arg, not here).
            overrides: Optional runtime capability overrides. Use
                ``CapabilityOverrides(enable_hitt=True/False)`` to override
                the HITT or bridge capability ceiling for this run; None means
                each flag inherits its spec ceiling. ``dispatch_mode`` follows
                the F_62 rule instead: None -> "autonomous", "scheduled" must
                be explicit and requires the spec ceiling.
            defer_event_publish: Buffer the build-time events (member_spawned
                for identity-only members, then team_created) instead of
                publishing them here. Only the framework bootstrap branch of
                ``CoordinationKernel.start`` sets this: it builds the team
                before its own topic subscriptions exist, and the message bus
                drops subscriber-less publishes without replay. The buffered
                events are handed to ``_pending_build_events`` and published by
                ``flush_pending_build_events`` once the subscriptions are up —
                this start, or the next one when anything in between fails.
        """
        # Step 0: a team that already exists is taken over, not rebuilt. The
        # case this exists for is NEW_TEAM_IN_SESSION -- a fresh session
        # inheriting a team that is already running. A child agent session
        # shares the team session id, so a new session means an empty history:
        # the build_team tool result that carries the collaboration policy is
        # gone, while the team, its roster and its tasks are all still there.
        # Since that call is the single place the policy is handed over (F_76),
        # failing here would leave that leader with the bootstrap alone.
        # (COLD_RECOVER keeps its history and normally does not call build_team
        # again; idempotence is just harmless insurance for it.)
        existing = await self.db.team.get_team(self.team_name)
        if existing is not None:
            await self._reattach_team(existing)
            return

        enable_hitt = overrides.enable_hitt if overrides is not None else None
        enable_bridge = overrides.enable_bridge if overrides is not None else None
        enable_task_verification = overrides.enable_task_verification if overrides is not None else None
        # Step A: enforce spec ceiling
        if enable_hitt is True and not self._spec_enable_hitt:
            raise_error(
                StatusCode.AGENT_TEAM_CONFIG_INVALID,
                reason=(
                    "build_team(enable_hitt=True) requires TeamAgentSpec.enable_hitt=True "
                    "(capability ceiling). Spec has enable_hitt=False — cannot enable HITT "
                    "at build_team time."
                ),
            )
        if enable_bridge is True and not self._spec_enable_bridge:
            raise_error(
                StatusCode.AGENT_TEAM_CONFIG_INVALID,
                reason=(
                    "build_team(enable_bridge=True) requires TeamAgentSpec.enable_bridge=True "
                    "(capability ceiling). Spec has enable_bridge=False — cannot enable Bridge "
                    "at build_team time."
                ),
            )

        # Step B: compute effective flag and persist on backend so all
        # downstream spawn paths see a single source of truth.
        effective_enable_hitt = self._spec_enable_hitt if enable_hitt is None else enable_hitt
        self._enable_hitt = effective_enable_hitt
        effective_enable_bridge = self._spec_enable_bridge if enable_bridge is None else enable_bridge
        self._enable_bridge = effective_enable_bridge
        effective_task_verification = self._spec_enable_task_verification and (
            enable_task_verification if enable_task_verification is not None else True
        )
        self._enable_task_verification = effective_task_verification

        # Create team in database. dispatch_mode is recorded from the spec
        # (informational — the spec is the runtime source of truth, F_62);
        # the effective verification flag is persisted alongside.
        team_name = self.team_name
        leader_member_name = self.member_name
        host_members = [member for member in self.predefined_members if member.role_type == TeamRole.HOST_MANAGED]
        if host_members:
            name_counts = Counter(member.member_name for member in self.predefined_members)
            for member in host_members:
                error = self._host_managed_identity_error(member.member_name, member.display_name)
                if error:
                    raise ValueError(error)
                if member.member_name == leader_member_name or name_counts[member.member_name] > 1:
                    raise ValueError(f"Duplicate predefined member name: {member.member_name}")
        success = await self.db.team.create_team(
            team_name=team_name,
            display_name=display_name,
            leader_member_name=leader_member_name,
            desc=desc,
            dispatch_mode=self.dispatch_mode,
            enable_task_verification=effective_task_verification,
        )

        if not success:
            raise RuntimeError(f"Failed to create team {team_name}")

        # Register hosts before writing the leader or publishing any member events.
        try:
            for member in host_members:
                result = await self._register_host_managed_member(member.member_name, member.display_name, member.desc)
                if not result.ok:
                    raise ValueError(result.reason)
        except (Exception, asyncio.CancelledError):
            try:
                await self.db.team.delete_team(team_name)
            except Exception:
                team_logger.error("Failed to roll back team %s after host registration failed",
                                  team_name, exc_info=True)
            raise

        # Write the team-level identity files (team_card.md, team_prompt.md)
        # now that the team row exists — their values come from this row's
        # desc (the prompt column is currently write-only, see build_team).
        self._write_team_identity(team_name, desc)

        # Register leader as a member — starts busy/running immediately. The
        # row must carry role='leader': every DB-backed reader (MemberInfo /
        # ops.team members / monitor views) echoes the stored role, and the
        # leader identity is NOT derivable from the row alone (the team
        # table's leader_member_name is the only other carrier). Missing the
        # role= here used to persist 'teammate' and mislabel the leader in
        # every consumer.
        leader_card_id = f"{team_name}_{leader_member_name}"
        leader_card = AgentCard(
            id=leader_card_id,
            name=leader_display_name,
            description=leader_desc,
        )
        await self.spawn_member(
            member_name=leader_member_name,
            display_name=leader_display_name,
            agent_card=leader_card,
            desc=leader_desc,
            prompt=self._leader_prompt,
            status=MemberStatus.BUSY,
            execution_status=ExecutionStatus.RUNNING,
            mode=MemberMode.BUILD_MODE,
            allocation=self.leader_allocation,
            role=TeamRole.LEADER,
        )

        # Register predefined teammates (UNSTARTED, launched later via broadcast).
        # Human agents are filtered out and handled by
        # ``_spawn_human_agents`` so they never enter the startup loop.
        # Bridge agents share the teammate registration path (they are
        # full teammates locally) but are skipped if ``enable_bridge``
        # is disabled on this run.
        skipped_bridge_specs: list[BridgeMemberSpec] = []
        for member_spec in self.predefined_members:
            if member_spec.role_type == TeamRole.HUMAN_AGENT:
                continue
            # Host-managed and passive human members register as READY
            # through their own paths and have no runtime to start.
            if member_spec.role_type in (TeamRole.HOST_MANAGED, TeamRole.PASSIVE_HUMAN):
                continue
            if isinstance(member_spec, BridgeMemberSpec) and not effective_enable_bridge:
                skipped_bridge_specs.append(member_spec)
                # Drop the index entry as well so downstream code does
                # not treat it as a bridge when ``enable_bridge`` is off.
                self._bridge_member_specs.pop(member_spec.member_name, None)
                continue
            member_card_id = f"{team_name}_{member_spec.member_name}"
            member_card = AgentCard(
                id=member_card_id,
                name=member_spec.display_name,
                description=member_spec.desc,
            )
            allocation = self.allocate_model(member_spec.model_name)
            cli_agent = (
                member_spec.external_cli.cli_agent
                if isinstance(member_spec, ExternalCliMemberSpec)
                else None
            )
            if cli_agent and allocation is not None and allocation.route_tag:
                # Route tags pin in-process model-group members; an external CLI
                # cannot run on the logical "*" entry, so keep it unallocated.
                allocation = None
            await self.spawn_member(
                member_name=member_spec.member_name,
                display_name=member_spec.display_name,
                agent_card=member_card,
                desc=member_spec.desc,
                prompt=member_spec.prompt,
                status=MemberStatus.UNSTARTED,
                execution_status=ExecutionStatus.IDLE,
                mode=self.teammate_mode,
                allocation=allocation,
                role=member_spec.role_type,
                cli_agent=cli_agent,
                goal=member_spec.goal,
            )
        if skipped_bridge_specs:
            team_logger.warning(
                "Skipped %d predefined BRIDGE_AGENT(s) for team %s because "
                "build_team(enable_bridge=False) overrode the spec capability",
                len(skipped_bridge_specs),
                team_name,
            )

        # HITT: register every declared human member when the effective
        # capability is on. When the leader passed enable_hitt=False at
        # build_team time, all predefined human specs are skipped
        # (the ceiling itself stays open per the spec, but this run
        # declined to engage HITT).
        human_specs = [m for m in self.predefined_members if m.role_type == TeamRole.HUMAN_AGENT]
        if effective_enable_hitt:
            for human_spec in human_specs:
                await self.spawn_human_agent(
                    member_name=human_spec.member_name,
                    display_name=human_spec.display_name,
                    desc=human_spec.desc,
                    prompt=human_spec.prompt,
                )
        elif human_specs:
            team_logger.warning(
                "Skipped %d predefined HUMAN_AGENT(s) for team %s because "
                "build_team(enable_hitt=False) overrode the spec capability",
                len(human_specs),
                team_name,
            )

        # Passive humans ride the same gate: predefined PASSIVE_HUMAN specs
        # register (as READY roster identities) only when HITT is engaged.
        passive_specs = [m for m in self.predefined_members if m.role_type == TeamRole.PASSIVE_HUMAN]
        # From here on, the build-time events fire: member_spawned for
        # passive humans and host-managed members, then team_created. Under
        # ``defer_event_publish`` they are buffered (see
        # ``_publish_or_defer``) — publishing now would drop them on the
        # topicless bus, because the framework bootstrapper has not
        # subscribed to its topics yet. Activation and cleanup live in this
        # try/finally so no failure path leaves the buffer latched open.
        deferred_events: list[tuple[str, EventMessage]] = []
        if defer_event_publish:
            self._deferred_events = deferred_events
        try:
            if effective_enable_hitt:
                for passive_spec in passive_specs:
                    await self.spawn_passive_human(
                        member_name=passive_spec.member_name,
                        display_name=passive_spec.display_name,
                        desc=passive_spec.desc,
                    )
            elif passive_specs:
                team_logger.warning(
                    "Skipped %d predefined PASSIVE_HUMAN(s) for team %s because "
                    "build_team(enable_hitt=False) overrode the spec capability",
                    len(passive_specs),
                    team_name,
                )

            if self._on_team_built is not None:
                try:
                    await self._on_team_built()
                except Exception as e:
                    team_logger.error(f"on_team_built callback failed for team {team_name}: {e}")

            for member in host_members:
                await self._publish_host_managed_registration(member.member_name)

            # Publish team created event
            session_id = get_session_id()
            try:
                buffered = await self._publish_or_defer(
                    topic_id=TeamTopic.TEAM.build(session_id, team_name),
                    message=EventMessage.from_event(
                        TeamCreatedEvent(
                            team_name=team_name,
                            display_name=display_name,
                            leader_member_name=leader_member_name,
                            created=TeamDatabase.get_current_time(),
                        ),
                    ),
                )
                if not buffered:
                    team_logger.debug(f"Team created event published: {team_name}")
            except Exception as e:
                team_logger.error(f"Failed to publish team created event for {team_name}: {e}")

            team_logger.info(f"Team {team_name} created successfully")
            # Hand the buffer over to the pending list — the single channel
            # the kernel reads. A failure anywhere between here and the
            # kernel's flush (workspace init, memory toolkit, bus start,
            # transport subscription) leaves it parked on the backend, and
            # the next start — recovery included — flushes it after its own
            # subscriptions are up.
            if defer_event_publish:
                self._pending_build_events.extend(deferred_events)
        finally:
            if defer_event_publish:
                self._deferred_events = None

    async def spawn_human_agent(
        self,
        *,
        member_name: str,
        display_name: Optional[str] = None,
        desc: Optional[str] = None,
        prompt: Optional[str] = None,
    ) -> MemberOpResult:
        """Register a human-agent member as an UNSTARTED team member.

        Public method called by ``build_team`` (for predefined HUMAN_AGENT
        specs) and ``SpawnMemberTool`` (when ``role_type='human_agent'``).
        Human agents share the standard spawn path with teammates so they
        get a real DeepAgent runtime (LLM + tools) the user can drive
        through ``HumanAgentInbox``. Status starts at UNSTARTED so
        ``startup()`` picks them up and the leader's
        ``_on_teammate_created`` callback spawns them just like any other
        member; role-aware rail filtering inside the configurator then
        strips the team-coordination rails (FirstIterationGate /
        TeamToolApprovalRail) and swaps the autonomous-claim path
        (``claim_task``) for a self-only completion tool. The shared
        ``send_message`` is still attached so the user can ask the
        avatar to relay outbound messages; the HITT prompt section
        binds it to user-driven instructions only.

        Args:
            member_name: Unique member identifier for the human.
            display_name: Optional display label; falls back to the
                framework-managed default when omitted.
            desc: Optional member description; falls back to the
                framework default.
            prompt: Optional startup hint forwarded to the avatar.

        Returns:
            ``MemberOpResult``. Returns failure when HITT is disabled
            (``MemberOpResult.fail``) or the underlying member create
            fails. Caller (tool layer) propagates ``reason`` to the LLM.
        """
        if not self._enable_hitt:
            return MemberOpResult.fail(
                "Cannot spawn human agent: HITT capability is disabled "
                "(enable_hitt=False on TeamAgentSpec or build_team)"
            )

        resolved_display_name = display_name or t("hitt.human_agent_display_name")
        resolved_desc = desc or t("hitt.human_agent_default_desc")
        member_card = AgentCard(
            id=f"{self.team_name}_{member_name}",
            name=resolved_display_name,
            description=resolved_desc,
        )
        result = await self.spawn_member(
            member_name=member_name,
            display_name=resolved_display_name,
            agent_card=member_card,
            desc=resolved_desc,
            prompt=prompt,
            status=MemberStatus.UNSTARTED,
            execution_status=ExecutionStatus.IDLE,
            mode=MemberMode.BUILD_MODE,
            role=TeamRole.HUMAN_AGENT,
        )
        if not result.ok:
            team_logger.warning(
                "Failed to register human agent '%s' for team %s: %s",
                member_name,
                self.team_name,
                result.reason,
            )
        return result

    async def spawn_host_managed_member(
        self, *, member_name: str, display_name: str, desc: str = "",
    ) -> MemberOpResult:
        """Register an externally executed AI member without creating a runtime."""
        error = self._host_managed_identity_error(member_name, display_name)
        if error:
            return MemberOpResult.fail(error)
        result = await self._register_host_managed_member(member_name, display_name, desc)
        if result.ok:
            await self._publish_host_managed_registration(member_name)
        return result

    def _host_managed_identity_error(self, member_name: str, display_name: str) -> str | None:
        from openjiuwen.agent_teams.tools.tool_permissions import _MEMBER_NAME_PATTERN
        from openjiuwen.agent_teams.constants import RESERVED_MEMBER_NAMES

        if not isinstance(member_name, str) or not _MEMBER_NAME_PATTERN.fullmatch(member_name):
            return "Invalid host-managed member name"
        if member_name in RESERVED_MEMBER_NAMES or member_name == self.leader_member_name:
            return "Reserved host-managed member name"
        if not isinstance(display_name, str) or not display_name.strip():
            return "A host-managed member needs a display name"
        return None

    async def _register_host_managed_member(
        self, member_name: str, display_name: str, desc: str,
    ) -> MemberOpResult:
        return await self.spawn_member(
            member_name=member_name, display_name=display_name,
            agent_card=AgentCard(id=f"{self.team_name}_{member_name}", name=display_name, description=desc),
            desc=desc, status=MemberStatus.READY, execution_status=ExecutionStatus.IDLE,
            mode=MemberMode.BUILD_MODE, role=TeamRole.HOST_MANAGED,
        )

    async def _publish_or_defer(self, topic_id: str, message: EventMessage) -> bool:
        """Publish one team event now, or buffer it while deferral is active.

        Returns True when the event was appended to the deferred buffer
        instead of being published — only framework bootstrap activates the
        buffer inside ``build_team``, and the buffered events are handed to
        ``_pending_build_events`` and published by
        :meth:`flush_pending_build_events` once the leader's transport
        subscriptions are up. Callers keep their own best-effort error
        handling around this call: buffering itself cannot fail.
        """
        if self._deferred_events is not None:
            self._deferred_events.append((topic_id, message))
            return True
        await self.messager.publish(topic_id=topic_id, message=message)
        return False

    async def flush_pending_build_events(self) -> None:
        """Publish build-time events buffered by ``build_team``.

        Called by the leader kernel once ``subscribe_transport`` succeeded —
        on every start, so events a mid-``start`` failure left parked on the
        backend are flushed by the next (recovery) start too. Each publish
        keeps the build-path best-effort semantics: a failure is logged and
        the loop moves on. The buffer is cleared for the whole pass — every
        event gets at most one publish attempt, no retries that would
        duplicate notices already delivered.
        """
        pending, self._pending_build_events = self._pending_build_events, []
        for topic_id, message in pending:
            try:
                await self.messager.publish(topic_id=topic_id, message=message)
            except Exception as e:
                team_logger.error("Failed to publish deferred event on topic {}: {}", topic_id, e)

    async def _publish_host_managed_registration(self, member_name: str) -> None:
        try:
            await self._publish_or_defer(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(MemberSpawnedEvent(
                    team_name=self.team_name, member_name=member_name,
                )),
            )
        except Exception:
            team_logger.error("Failed to publish host-managed registration", exc_info=True)

    async def register_host_managed_inbound(self, member_name: str, callback: Any) -> None:
        """Attach or clear the host receiver for one registered AI identity."""
        member = await self.db.member.get_member(member_name, self.team_name)
        if member is None or member.role != TeamRole.HOST_MANAGED.value:
            raise KeyError(f"Not a host-managed member: {member_name}")
        if callback is None:
            self._host_managed_inbound_callbacks.pop(member_name, None)
        elif callable(callback):
            self._host_managed_inbound_callbacks[member_name] = callback
        else:
            raise TypeError("The host receiver must be callable")

    async def notify_host_managed_inbound(self, message: Any) -> None:
        """Notify mentioned hosts of a persisted public message; hosts own durable acceptance."""
        import inspect

        session_id = getattr(message, "session_id", None) or get_session_id()
        message_id = getattr(message, "message_id", None)
        for name in message.mentions:
            callback = self._host_managed_inbound_callbacks.get(name)
            if callback is None or name == message.sender:
                continue
            key = (session_id, message_id, name) if message_id else None
            if key is not None:
                if key in self._host_deliveries_in_flight or key in self._recent_host_deliveries:
                    continue
                self._host_deliveries_in_flight.add(key)
            try:
                if inspect.iscoroutinefunction(callback):
                    await callback(message)
                else:
                    result = await asyncio.to_thread(callback, message)
                    if inspect.isawaitable(result):
                        await result
            except Exception:
                team_logger.error("Host-managed delivery failed; host must retry", exc_info=True)
            else:
                if key is not None:
                    self._recent_host_deliveries[key] = None
                    if len(self._recent_host_deliveries) > _MAX_RECENT_HOST_DELIVERIES:
                        self._recent_host_deliveries.pop(next(iter(self._recent_host_deliveries)))
            finally:
                if key is not None:
                    self._host_deliveries_in_flight.discard(key)

    async def spawn_passive_human(
        self,
        *,
        member_name: str,
        display_name: Optional[str] = None,
        desc: Optional[str] = None,
    ) -> MemberOpResult:
        """Register a passive human member that is READY from birth.

        Public method called by ``build_team`` (for predefined
        PASSIVE_HUMAN specs) and ``SpawnPassiveHumanTool`` (dynamic
        spawn). A passive member has **no avatar**: no harness, no LLM,
        no prompt, no coordination loop — just a roster row and a
        message-bus address. Team-side traffic reaches the controlling
        human through the HITT inbound callback, and the human acts back
        via ``HumanAgentMessage`` (bus messages) or the
        ``HumanAgentToolCall`` passthrough (tools executed by the runtime
        under this member's identity).

        Status starts at READY — a legal settled state — so the startup
        sweep (which only looks for UNSTARTED rows) never picks the
        member up and no recovery path may spawn a runtime for it.
        Events: ``MemberSpawnedEvent`` is published here (best-effort)
        because the shared ``_spawn_and_publish`` helper is owned by the
        startup path this role deliberately skips.

        Args:
            member_name: Unique member identifier for the human.
            display_name: Optional display label; falls back to the
                framework-managed default when omitted.
            desc: Optional member description; falls back to the
                framework default.

        Returns:
            ``MemberOpResult``. Returns failure when HITT is disabled
            (``MemberOpResult.fail``) or the underlying member create
            fails.
        """
        if not self._enable_hitt:
            return MemberOpResult.fail(
                "Cannot spawn passive human: HITT capability is disabled "
                "(enable_hitt=False on TeamAgentSpec or build_team)"
            )

        resolved_display_name = display_name or t("hitt.passive_human_display_name")
        resolved_desc = desc or t("hitt.passive_human_default_desc")
        member_card = AgentCard(
            id=f"{self.team_name}_{member_name}",
            name=resolved_display_name,
            description=resolved_desc,
        )
        result = await self.spawn_member(
            member_name=member_name,
            display_name=resolved_display_name,
            agent_card=member_card,
            desc=resolved_desc,
            status=MemberStatus.READY,
            execution_status=ExecutionStatus.IDLE,
            mode=MemberMode.BUILD_MODE,
            role=TeamRole.PASSIVE_HUMAN,
        )
        if not result.ok:
            team_logger.warning(
                "Failed to register passive human '%s' for team %s: %s",
                member_name,
                self.team_name,
                result.reason,
            )
            return result

        try:
            buffered = await self._publish_or_defer(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MemberSpawnedEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                    ),
                ),
            )
            if not buffered:
                team_logger.debug("Member spawned event published: {}", member_name)
        except Exception as e:
            team_logger.error("Failed to publish member spawned event for {}: {}", member_name, e)

        team_logger.info("Passive human member {} registered as READY", member_name)
        return result

    async def is_human_agent(self, member_name: Optional[str]) -> bool:
        """Whether ``member_name`` is a registered human member (avatar or passive).

        Queries ``team_member.role`` from DB on every call — no in-memory
        cache, so the answer is always current regardless of when the
        member was spawned.
        """
        if not member_name:
            return False
        member_dao = self.db.member
        if member_dao is None:
            return False
        return await member_dao.is_human_agent(self.team_name, member_name)

    async def is_passive_human(self, member_name: Optional[str]) -> bool:
        """Whether ``member_name`` is a registered passive human member.

        The flavor probe that splits the human family: passive members
        have no avatar, so they may drive the tool-call passthrough and
        must never be routed through avatar-driving paths. Same DB-probe
        discipline as :meth:`is_human_agent` (no in-memory cache).
        """
        if not member_name:
            return False
        member_dao = self.db.member
        if member_dao is None:
            return False
        return await member_dao.is_passive_human(self.team_name, member_name)

    async def is_live_human_agent(self, member_name: str | None) -> bool:
        """Whether ``member_name`` is a human member still on the team.

        Covers both flavors (avatar and passive). Narrower than
        :meth:`is_human_agent`: a member whose status is in
        ``MEMBER_DEPARTED_STATUSES`` (shutdown requested / shut down) answers
        False. The HITT task lock in ``UpdateTaskTool`` keys on this, so
        shutting a human down releases the tasks it still holds back to the
        leader instead of stranding them.
        """
        if not member_name:
            return False
        member_dao = self.db.member
        if member_dao is None:
            return False
        return await member_dao.is_live_human_agent(self.team_name, member_name)

    async def is_reachable_human_agent(self, member_name: str | None) -> bool:
        """Whether ``member_name`` is a human-agent member that can still be delivered to.

        Looser than :meth:`is_live_human_agent`: only a fully SHUTDOWN member is
        excluded. A member with shutdown merely *requested* is still reachable,
        and has to be — ``shutdown_member`` flips the status before it sends the
        notice, so cutting delivery at the request would drop the very message
        telling that member's controller it was removed.
        """
        if not member_name:
            return False
        member_dao = self.db.member
        if member_dao is None:
            return False
        return await member_dao.is_reachable_human_agent(self.team_name, member_name)

    async def get_member_status(self, member_name: str) -> str | None:
        """Current persisted status of ``member_name``, or None if unknown.

        Narrow projection used by the coordination layer's harness-input gate.
        """
        member_dao = self.db.member
        if member_dao is None:
            return None
        return await member_dao.get_member_status(self.team_name, member_name)

    async def get_member_lifetime(self, member_name: str) -> str | None:
        """Retirement policy (``options.lifetime``) of ``member_name``, or None (resident).

        Narrow projection read once by the member's own retire settle
        (``shutdown_self`` / ``finalize_member``) to pick SHUTDOWN vs DORMANT.
        """
        return await self.db.member.get_member_lifetime(self.team_name, member_name)

    async def list_retirable_members(self) -> list[tuple[str, str, str]]:
        """``(member_name, status, lifetime)`` for live members carrying a retirement policy."""
        return await self.db.member.list_retirable_members(self.team_name)

    async def list_retired_members(self) -> set[str]:
        """Names of members that left the team for good (``SHUTDOWN``).

        No startup path brings a ``SHUTDOWN`` member back, so work still
        assigned to one has nobody to run it until the leader reassigns it.
        """
        return await self.db.member.list_shutdown_members(self.team_name)

    async def delete_unstarted_member(self, member_name: str) -> bool:
        """Roll back an inline member that never left UNSTARTED (F_118).

        The exact inverse of ``spawn_member``: the row goes, and when the
        evolvable workspace is on, the member workspace ``spawn_member``
        prepared (link + dynamic real dir holding the identity md) is released
        and the cache entries it primed are dropped. Filesystem cleanup is
        best-effort; a leftover directory is logged, never raised.
        """
        deleted = await self.db.member.delete_unstarted_member(member_name, self.team_name)
        if not deleted:
            return False
        # An external-CLI member also left its CLI kind mapping behind.
        self._external_cli_specs.pop(member_name, None)
        self._pending_forks.pop(member_name, None)
        if self._spec_evolution_enabled and self.workspace_cache is not None:
            from openjiuwen.agent_teams.team_workspace.binder import MemberWorkspaceBinder

            try:
                binder = MemberWorkspaceBinder()
                binder.release(self.team_name, member_name, member_workspace_prefix=self._member_workspace_prefix)
                binder.delete_if_zero(
                    self.team_name, member_name, member_workspace_prefix=self._member_workspace_prefix
                )
            except Exception as exc:
                team_logger.warning("Workspace of rolled-back member {} was not removed: {}", member_name, exc)
            self.workspace_cache.fill_member_field(member_name, "desc", None)
            self.workspace_cache.fill_member_field(member_name, "prompt", None)
        return True

    async def register_human_agent_inbound(
        self,
        member_name: str,
        callback: Optional[Any],
    ) -> None:
        """Register / clear a team→user notification callback for a human agent.

        Phase-2 HITT does not let a human agent's LLM consume team-side
        messages; instead the runtime forwards them to the SDK / business
        layer via this callback. ``callback=None`` removes a prior
        registration. Unknown member names raise ``KeyError`` so typos
        surface immediately rather than silently dropping notifications.
        """
        if not await self.is_human_agent(member_name):
            names = await self.human_agent_names()
            raise KeyError(
                f"'{member_name}' is not a registered human-agent member; registered members: {sorted(names)}"
            )
        if callback is None:
            self._human_agent_inbound_callbacks.pop(member_name, None)
        else:
            self._human_agent_inbound_callbacks[member_name] = callback

    def get_human_agent_inbound(self, member_name: str) -> Optional[Any]:
        """Return the inbound callback registered for ``member_name``, if any."""
        return self._human_agent_inbound_callbacks.get(member_name)

    async def human_agent_names(self) -> frozenset[str]:
        """Snapshot of currently registered human-agent member names.

        Queries ``team_member.role`` from DB — no in-memory cache, so
        the answer always reflects the current roster.
        """
        member_dao = self.db.member
        if member_dao is None:
            return frozenset()
        names = await member_dao.list_human_agent_names(self.team_name)
        return frozenset(names)

    async def live_human_agent_names(self) -> frozenset[str]:
        """Snapshot of human-agent members that have not left the team.

        Batch counterpart of :meth:`is_live_human_agent`; members that have
        been shut down are excluded. Used by the cancel-all path so the
        leftovers of a departed human are cancelled like any other member's.
        """
        member_dao = self.db.member
        if member_dao is None:
            return frozenset()
        names = await member_dao.list_live_human_agent_names(self.team_name)
        return frozenset(names)

    async def reachable_human_agent_names(self) -> frozenset[str]:
        """Snapshot of human-agent members that can still be delivered to.

        Batch counterpart of :meth:`is_reachable_human_agent`; only fully
        SHUTDOWN members are excluded. Used to fan a broadcast out to human
        controllers.
        """
        member_dao = self.db.member
        if member_dao is None:
            return frozenset()
        names = await member_dao.list_reachable_human_agent_names(self.team_name)
        return frozenset(names)

    def hitt_enabled(self) -> bool:
        """Whether the HITT capability is currently engaged for this team.

        Reflects the runtime effective flag (set by ``TeamAgentSpec`` and
        possibly downgraded by ``build_team(enable_hitt=False)``), not
        the live roster. Used by tools and rails to decide whether
        human-agent operations are admissible at all — gating on this
        flag avoids the chicken-and-egg of "no humans yet, so HITT looks
        off" while ``spawn_human_agent`` waits to be called.
        """
        return self._enable_hitt

    def mark_history_restored(self) -> None:
        """Record that this run restored a conversation containing the policy.

        Called on both paths that continue the *same* session: cold recovery
        (``TeamAgent.recover_from_session``) and resume from pause
        (``TeamRuntimeManager``). The child agent session shares the
        team session id, so the leader's history comes back with the original
        ``build_team`` result -- and therefore the collaboration policy -- still
        in it. See :meth:`rejects_rebuild`.
        """
        self._history_restored = True

    def history_restored(self) -> bool:
        """Whether this run continues an earlier conversation of the same session."""
        return self._history_restored

    def clear_history_restored(self) -> None:
        """Record that the restored conversation does not hold the policy after all.

        A team the host materialized through ``build_team`` on the backend
        (rather than the tool) can be resumed or recovered before its leader
        ever ran a turn. That history carries no policy, so the tool must stay callable:
        it is the only way the leader can receive it.
        """
        self._history_restored = False

    async def rejects_rebuild(self) -> bool:
        """Whether ``build_team`` must refuse to run on this team.

        A continued session already holds the policy in its history, and
        that result is never compacted away, so calling ``build_team`` again
        buys nothing and costs a round -- and a leader that does it is usually
        confused about whether its team exists, which the refusal corrects.

        Both conditions are required. ``_history_restored`` alone is not
        enough: a recovered leader whose team was disbanded (its own
        ``clean_team``, or the operator's ``delete_agent_team``) has no team
        row left and genuinely does need to build one. The team row is what
        says a team is there to be rejoined.

        Returns:
            True when the leader is already attached, with history, to a team
            that still exists.
        """
        if not self._history_restored:
            return False
        return await self.db.team.team_exists(self.team_name)

    def team_taken_over(self) -> bool:
        """Whether ``build_team`` took over an existing team instead of creating one.

        Read by ``BuildTeamTool`` so the result says which happened: a leader
        that inherited a running team must not go on to spawn the members that
        are already on its roster.
        """
        return self._team_taken_over

    def task_verification_enabled(self) -> bool:
        """Whether task verification is expected for this team instance.

        Prompt-level guidance flag (F_62): the leader is asked to assign
        reviewers when creating tasks. The reviewer machinery itself works
        regardless of this flag.
        """
        return self._enable_task_verification

    # ------------------------------------------------------------------
    # Bridge-agent surface
    # ------------------------------------------------------------------

    def bridge_enabled(self) -> bool:
        """Whether the Bridge capability is currently engaged.

        Symmetric to ``hitt_enabled``. Tools / rails / coordination
        handlers gate on this — it's True when both the spec ceiling
        and the ``build_team`` runtime switch allow bridges.
        """
        return self._enable_bridge

    def is_bridge_agent(self, member_name: Optional[str]) -> bool:
        """Whether ``member_name`` is a registered bridge-agent member."""
        if not member_name:
            return False
        return member_name in self._bridge_member_specs

    def bridge_agent_names(self) -> frozenset[str]:
        """Snapshot of currently registered bridge-agent member names."""
        return frozenset(self._bridge_member_specs.keys())

    def get_bridge_member_spec(self, member_name: str) -> Optional[BridgeMemberSpec]:
        """Return the ``BridgeMemberSpec`` for ``member_name``, or None.

        Returned spec carries ``mailbox_inject_mode`` / ``protocol`` /
        ``adapter_config`` — single source of truth for the mailbox
        auto-forward path.
        """
        return self._bridge_member_specs.get(member_name)

    def set_bridge_adapter(
        self,
        member_name: str,
        adapter: Optional[BridgeProtocolAdapter],
    ) -> None:
        """Register / clear the protocol adapter for a bridge member.

        SDK / business layer calls this after spawn to wire a concrete
        adapter instance. ``adapter=None`` removes a prior registration
        (the bridge then falls back to ``REMOTE_UNAVAILABLE_SENTINEL``).
        Unknown member names raise ``KeyError`` so typos surface
        immediately instead of silently dropping the relay.
        """
        if member_name not in self._bridge_member_specs:
            raise KeyError(
                f"'{member_name}' is not a registered bridge-agent member; "
                f"registered members: {sorted(self._bridge_member_specs.keys())}"
            )
        if adapter is None:
            self._bridge_adapters.pop(member_name, None)
        else:
            self._bridge_adapters[member_name] = adapter

    def get_bridge_adapter(self, member_name: str) -> Optional[BridgeProtocolAdapter]:
        """Return the adapter registered for ``member_name``, or None."""
        return self._bridge_adapters.get(member_name)

    async def spawn_bridge_agent(
        self,
        *,
        member_name: str,
        display_name: str,
        desc: str = "",
        prompt: str,
        model_name: Optional[str] = None,
        mailbox_inject_mode: BridgeMailboxInjectMode = BridgeMailboxInjectMode.PASSTHROUGH,
        protocol: str = "",
        adapter_config: Optional[dict[str, Any]] = None,
    ) -> MemberOpResult:
        """Register a bridge-agent member dynamically.

        Used by ``SpawnMemberTool`` when ``role_type='bridge_agent'``.
        Predefined bridge members are registered inline in
        ``build_team`` and reach this method only via the dynamic path.

        Bridge members share the standard teammate DB row (so they
        appear in the roster, accept tasks, send messages exactly like
        a teammate) and additionally index into
        ``_bridge_member_specs`` so the coordination message handler
        can find their mailbox configuration at deliver time.

        Args:
            member_name: Unique member identifier.
            display_name: Human-readable label.
            desc: Public description — the field peers see in the roster
                and ``list_members``. Optional; defaults to empty.
            prompt: Private briefing the remote agent adopts as its own
                system prompt via ``adapter.connect``. Required — it is
                what makes the remote act as this member.
            model_name: Optional model pool hint forwarded to the
                allocator (``None`` falls back to per-agent default).
            mailbox_inject_mode: Outbound wrap format for inbound
                messages relayed to the remote.
            protocol: Adapter lookup key. Empty string in Phase-1.
            adapter_config: Free-form adapter parameters (timeout,
                endpoint, ...). Passed verbatim to ``adapter.connect``.

        Returns:
            ``MemberOpResult``. Returns failure when Bridge capability
            is disabled or the underlying ``spawn_member`` rejects the
            registration.
        """
        if not self._enable_bridge:
            return MemberOpResult.fail(
                "Cannot spawn bridge agent: Bridge capability is disabled "
                "(enable_bridge=False on TeamAgentSpec or build_team)"
            )

        if not prompt:
            return MemberOpResult.fail(
                "spawn_bridge_agent requires non-empty 'prompt' — it is the "
                "briefing the remote agent adopts via adapter.connect"
            )

        member_card = AgentCard(
            id=f"{self.team_name}_{member_name}",
            name=display_name,
            description=desc,
        )
        allocation = self.allocate_model(model_name)
        result = await self.spawn_member(
            member_name=member_name,
            display_name=display_name,
            agent_card=member_card,
            desc=desc,
            prompt=prompt,
            status=MemberStatus.UNSTARTED,
            execution_status=ExecutionStatus.IDLE,
            mode=self.teammate_mode,
            allocation=allocation,
            role=TeamRole.BRIDGE_AGENT,
        )
        if not result.ok:
            team_logger.warning(
                "Failed to register bridge agent '%s' for team %s: %s",
                member_name,
                self.team_name,
                result.reason,
            )
            return result

        self._bridge_member_specs[member_name] = BridgeMemberSpec(
            member_name=member_name,
            display_name=display_name,
            desc=desc,
            prompt=prompt,
            model_name=model_name,
            mailbox_inject_mode=mailbox_inject_mode,
            protocol=protocol,
            adapter_config=adapter_config or {},
        )
        return result

    # ------------------------------------------------------------------
    # External-CLI member support
    # ------------------------------------------------------------------

    async def restore_external_cli_specs_from_db(self) -> None:
        """Restore external CLI member routing from persisted member options."""
        from openjiuwen.agent_teams.tools.member_options import get_member_cli_agent

        members = await self.db.member.get_team_members(self.team_name)
        restored: dict[str, str] = {}
        for member in members:
            cli_agent = get_member_cli_agent(member)
            if cli_agent:
                restored[member.member_name] = cli_agent
        self._external_cli_specs.update(restored)

    async def is_external_cli_agent(self, member_name: str) -> bool:
        """Whether ``member_name`` is driven by an external CLI.

        Queries ``member_options.cli_agent`` from DB on every call — no
        in-memory cache, so the answer is always current regardless of when
        the member was spawned or whether
        :meth:`restore_external_cli_specs_from_db` has run yet. Mirrors
        :meth:`is_human_agent`: a role probe used outside the hot spawn
        path must read the persistent truth, because the in-memory
        ``_external_cli_specs`` is only repopulated by
        ``restore_external_cli_specs_from_db`` inside ``recover_team``; a
        caller reaching this before that restore (fresh build, post-
        ``clean_team`` rebuild, or any path that skips recover) would
        otherwise get a stale ``False`` for a real external-CLI member.
        """
        if not member_name:
            return False
        if self.db is None:
            return False
        from openjiuwen.agent_teams.tools.member_options import get_member_cli_agent

        row = await self.db.member.get_member(member_name, self.team_name)
        if row is None:
            return False
        return bool(get_member_cli_agent(row))

    def get_external_cli_agent(self, member_name: str) -> Optional[str]:
        """Return the cli_agent backend name for a member, or ``None``."""
        return self._external_cli_specs.get(member_name)

    def external_cli_agent_names(self) -> frozenset[str]:
        """Return a snapshot of all registered external-CLI member names."""
        return frozenset(self._external_cli_specs)

    def external_cli_config(self, cli_agent: str) -> Optional[ExternalCliAgentSpec]:
        """Return the static launch config for a ``cli_agent`` kind, or None."""
        return self._external_cli_configs.get(cli_agent)

    def external_cli_kinds(self) -> frozenset[str]:
        """Return the set of ``cli_agent`` kinds declared in the spec."""
        return frozenset(self._external_cli_configs)

    def builtin_models_enabled(self) -> bool:
        """Return whether any declared CLI kind offers built-in models to pick."""
        return any(config.builtin_models for config in self._external_cli_configs.values())

    def resolve_builtin_model(
        self,
        cli_agent: str,
        model: str,
        effort: str | None,
    ) -> tuple["MemberBuiltinModel | None", str]:
        """Validate a built-in model choice against the kind's declared catalog.

        Args:
            cli_agent: The member's CLI kind.
            model: The chosen built-in model name.
            effort: The chosen effort; ``None`` takes the model's default.

        Returns:
            ``(selection, "")`` on success, ``(None, reason)`` otherwise.
        """
        from openjiuwen.agent_teams.tools.member_options import MemberBuiltinModel

        config = self._external_cli_configs.get(cli_agent)
        if config is None or not config.builtin_models:
            return None, f"cli_agent '{cli_agent}' declares no builtin_models"
        declared = config.find_builtin_model(model)
        if declared is None:
            names = ", ".join(item.name for item in config.builtin_models)
            return None, f"builtin model '{model}' is not declared for cli_agent '{cli_agent}' (declared: {names})"
        if effort is not None and effort not in declared.efforts:
            allowed = ", ".join(declared.efforts) or "none"
            return None, f"effort '{effort}' is not supported by builtin model '{model}' (supported: {allowed})"
        return MemberBuiltinModel(model=model, effort=effort or declared.default_effort), ""

    async def set_member_model(
        self,
        member_name: str,
        *,
        model: str | None,
        effort: str | None,
    ) -> MemberModelSwitchResult:
        """Switch an external-CLI member's built-in model and/or effort.

        The choice is persisted first, so restarts and cold recovery keep it,
        then pushed to the running member through the hosting agent's hook.
        Only members on the CLI's own login qualify: a member on a pool
        endpoint (including a promoted auth fallback) cannot take a built-in
        model without changing endpoints.

        Args:
            member_name: The external-CLI member to switch.
            model: New built-in model; ``None`` keeps the current one.
            effort: New effort; ``None`` keeps the current effort, or takes
                the new model's default when ``model`` changes.

        Returns:
            The persisted selection and whether the running member switched now.
        """
        from openjiuwen.agent_teams.tools.member_options import (
            get_member_builtin_model,
            get_member_cli_agent,
            get_member_model_ref,
        )

        if not self.is_leader:
            return MemberModelSwitchResult(ok=False, reason="Only the leader can switch a member's model")
        if model is None and effort is None:
            return MemberModelSwitchResult(ok=False, reason="'model' or 'effort' is required")
        row = await self.db.member.get_member(member_name, self.team_name)
        if row is None:
            return MemberModelSwitchResult(ok=False, reason=f"Member '{member_name}' not found")
        cli_agent = get_member_cli_agent(row)
        if cli_agent is None:
            return MemberModelSwitchResult(ok=False, reason=f"Member '{member_name}' is not an external CLI member")
        if get_member_model_ref(row) is not None:
            return MemberModelSwitchResult(
                ok=False,
                reason=f"Member '{member_name}' runs on a team model pool endpoint; "
                "built-in models apply only to members on the CLI's own login",
            )
        current = get_member_builtin_model(row)
        target_model = model or (current.model if current is not None else None)
        if target_model is None:
            return MemberModelSwitchResult(
                ok=False,
                reason=f"Member '{member_name}' has no built-in model yet; 'model' is required",
            )
        # Changing only the effort keeps the current model; changing the model
        # without an effort takes that model's declared default.
        target_effort = effort if effort is not None or model is not None else current.effort
        selection, reason = self.resolve_builtin_model(cli_agent, target_model, target_effort)
        if selection is None:
            return MemberModelSwitchResult(ok=False, reason=reason)
        if not await self.db.member.update_member_builtin_model(member_name, self.team_name, selection):
            return MemberModelSwitchResult(ok=False, reason=f"Failed to persist the model of '{member_name}'")
        applied_live = False
        if self._member_model_fn is not None:
            try:
                applied_live = await self._member_model_fn(member_name, selection)
            except Exception as exc:
                # Persisted already: the member picks it up on its next start.
                team_logger.warning("Live model switch for member %s failed: %s", member_name, exc)
        return MemberModelSwitchResult(
            ok=True,
            model=selection.model,
            effort=selection.effort,
            applied_live=applied_live,
        )

    async def spawn_external_cli_agent(
        self,
        *,
        member_name: str,
        display_name: str,
        cli_agent: str,
        desc: str = "",
        prompt: str = "",
        model_name: Optional[str] = None,
        allocation: Optional["Allocation"] = None,
        fallback_allocation: Optional["Allocation"] = None,
        builtin_model: Optional["MemberBuiltinModel"] = None,
        member_config: Optional[ExternalCliAgentSpec] = None,
        agent_template: Optional["MemberAgentTemplate"] = None,
        lifetime: str | None = None,
    ) -> MemberOpResult:
        """Register an external-CLI teammate dynamically.

        The member shares the standard teammate DB row (it appears in the
        roster, claims tasks and sends messages like any teammate) but is
        recorded in ``_external_cli_specs`` so the spawn path drives it with
        an ``ExternalCliRuntime`` over the named CLI subprocess instead of a
        local DeepAgent. Registration happens before ``startup`` triggers
        the spawn, so ``build_context_from_db`` sees the mapping in time.

        Args:
            member_name: Unique member identifier.
            display_name: Human-readable label.
            cli_agent: External CLI backend name (``"claude"`` / ``"codex"`` / ...); see
                ``agent_teams/external/cli_agent/adapters.py``.
            desc: Public description stored on the member row (roster view).
                Optional; defaults to empty.
            prompt: Private working agreement of this member, delivered like
                a native teammate's. Optional; without it the member works
                from the team policy alone.
            model_name: Optional model-name hint; passed to the pool allocator
                to select a matching model endpoint.
            allocation: Optional pool allocation for this member; persisted as a
                ``{model_name, model_index}`` reference so credentials
                refreshes propagate without re-spawning.
            fallback_allocation: Required fallback allocation used only when
                the native CLI reports an authentication failure.
            builtin_model: Built-in CLI model (and effort) resolved through
                ``resolve_builtin_model``; mutually exclusive with
                ``allocation`` because it runs on the CLI's own login.
            member_config: Launch config this member actually runs with (an
                expert template's config merged over the declared kind
                config). The capability ceiling is unchanged — ``cli_agent``
                must still be declared; ``None`` uses the declared config.
            agent_template: Expert template reference persisted with the
                member; ``member_config`` is stored in it so the member is
                rebuilt with the same config on restart and cold recovery.
            lifetime: Retirement policy of a task-scoped member declared
                inline by scheduled ``create_task`` (F_118); ``None`` keeps
                the member resident.

        Returns:
            ``MemberOpResult`` — failure if the kind is not declared on the
            spec, its optional SDK is not installed, or the underlying
            ``spawn_member`` rejects the registration. A declared name the
            known backends do not recognize is deferred, not rejected here:
            it resolves through the ``team.create_harness`` extension chain
            at creation time and fails explicitly there when no plugin
            supplies a harness.
        """
        from openjiuwen.agent_teams.external.cli_agent.backends import (
            missing_sdk_requirement,
        )

        # Capability ceiling: the CLI kind must be pre-declared in
        # ``TeamAgentSpec.external_cli_agents`` (all launch knowledge is
        # static there; the spawn call only names the kind).
        if cli_agent not in self._external_cli_configs:
            declared = ", ".join(sorted(self._external_cli_configs)) or "<none>"
            return MemberOpResult.fail(
                f"cli_agent '{cli_agent}' is not declared in TeamAgentSpec.external_cli_agents "
                f"(declared: {declared}); add a static config entry for it first"
            )
        # Fail at registration rather than at the lazy startup triggered by the
        # first message: the SDK is only imported when the member process is
        # spawned, which would otherwise surface as an opaque send failure.
        missing_sdk = missing_sdk_requirement(cli_agent)
        if missing_sdk is not None:
            return MemberOpResult.fail(
                f"cli_agent '{cli_agent}' is unavailable: Python package '{missing_sdk.distribution}' "
                f"is not installed in this environment (install openjiuwen[{missing_sdk.extra}]); "
                "do not retry this member kind until the dependency is installed"
            )

        member_card = AgentCard(
            id=f"{self.team_name}_{member_name}",
            name=display_name,
            description=desc,
        )
        # Record the mapping before spawn_member so the later startup ->
        # build_context_from_db pass routes this member to the CLI path.
        self._external_cli_specs[member_name] = cli_agent
        result = await self.spawn_member(
            member_name=member_name,
            display_name=display_name,
            agent_card=member_card,
            desc=desc,
            prompt=prompt,
            status=MemberStatus.UNSTARTED,
            execution_status=ExecutionStatus.IDLE,
            mode=self.teammate_mode,
            role=TeamRole.EXTERNAL_CLI,
            cli_agent=cli_agent,
            allocation=allocation,
            fallback_allocation=fallback_allocation,
            builtin_model=builtin_model,
            lifetime=lifetime,
            agent_template=_with_member_config(agent_template, member_config),
        )
        if not result.ok:
            self._external_cli_specs.pop(member_name, None)
            team_logger.warning(
                "Failed to register external-cli agent '%s' for team %s: %s",
                member_name,
                self.team_name,
                result.reason,
            )
        return result
