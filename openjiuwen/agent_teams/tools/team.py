# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Agent Team Module

This module implements Agent Team which manages team members, tasks, and messages.
"""

import asyncio
import json
import shutil
import time
from dataclasses import dataclass, field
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
    from openjiuwen.agent_teams.models.allocator import Allocation

from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.interaction.bridge_protocol import BridgeProtocolAdapter
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    MemberCanceledEvent,
    MemberStatusChangedEvent,
    MemberShutdownEvent,
    MemberSpawnedEvent,
    TeamCleanedEvent,
    TeamCreatedEvent,
    TeamTopic,
    ToolApprovalResultEvent,
)
from openjiuwen.agent_teams.schema.status import (
    MEMBER_SETTLED_STATUSES,
    ExecutionStatus,
    MemberMode,
    MemberStatus,
    TaskStatus,
)
from openjiuwen.agent_teams.schema.team import (
    BridgeMailboxInjectMode,
    BridgeMemberSpec,
    ExternalCliAgentSpec,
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
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

# build_team circuit breaker threshold: the DB layer already retries each
# attempt 3x with backoff (~12s), so one LLM-level retry covers the genuinely
# transient window. After this many consecutive failures the circuit opens:
# further build_team calls are refused fast (no DB hit) with an explicit
# degrade-to-solo instruction instead of burning another retry cycle.
_BUILD_CIRCUIT_THRESHOLD = 2
# Unknown-state brake: a failed failure-state probe leaves "built or not"
# undeterminable. Those attempts deliberately do NOT feed the circuit
# (a transient DB stress must not poison into permanent degrade), but they
# must not be unbounded either — every retry re-hits the already-stressed
# DB (create_team attempt + probe retries). After this many consecutive
# undeterminable attempts the tool wrapper refuses fast (no DB hit) and
# directs degrade-to-solo. Any determinate outcome resets the streak.
_BUILD_UNKNOWN_THRESHOLD = 2
# Cooldown before a half-open probe after the unknown-state brake engaged.
# Without it the fast-refuse gate at the tool boundary blocks every path
# that could reset the streak (build_team / the state probe), turning two
# transient read failures into a session-permanent build_team lockout.
# After this cooldown one attempt is allowed again; a determinate outcome
# clears the streak, another unknown re-arms the cooldown.
_BUILD_UNKNOWN_COOLDOWN_SECONDS = 30.0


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


@dataclass
class MemberRestoreFailure:
    """One roster entry whose reconcile registration did not complete.

    ``member_name`` is the member-name routing token (or ``"roster"`` for a
    roster-read failure); ``reason`` is the human-readable cause. Keeping the
    two fields apart lets logs and the LLM-facing error format them
    consistently instead of parsing pre-joined strings.
    """

    member_name: str
    reason: str


@dataclass
class MemberReconcileReport:
    """Outcome of ``TeamBackend.reconcile_predefined_members``.

    ``expected`` counts the leader plus every predefined spec that the current
    capability flags say must exist; ``present`` counts how many of those are
    on the roster after the reconcile attempt. ``created`` / ``failed`` list
    the per-member outcomes for diagnostics (and for the LLM-facing error when
    the roster still cannot be completed).
    """

    expected: int = 0
    present: int = 0
    created: list[str] = field(default_factory=list)
    failed: list[MemberRestoreFailure] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True when every expected member is on the roster and none failed."""
        return not self.failed and self.present >= self.expected

    def failure_summary(self) -> str:
        """One-line ``name: reason; ...`` rendering for logs and tool errors."""
        return "; ".join(
            f"{item.member_name}: {item.reason}" for item in self.failed
        )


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
            dispatch_mode: str = "autonomous",
            enable_task_verification: bool = False,
            external_cli_agents: list[ExternalCliAgentSpec] | None = None,
            on_before_team_cleaned: Callable[[], Awaitable[None]] | None = None,
            on_team_cleaned: Callable[[], Awaitable[None]] | None = None,
            on_team_built: Callable[[], Awaitable[None]] | None = None,
            on_team_build_failed: Callable[[str], Awaitable[None]] | None = None,
            on_team_build_recovered: Callable[[], Awaitable[None]] | None = None,
            on_member_started: Callable[[str], Awaitable[None]] | None = None,
            member_reviver: Callable[[str], Awaitable[None]] | None = None,
            plan_storage_dir: str | None = None,
            plan_id: str | None = None,
            leader_member_name: str | None = None,
            leader_prompt: str = "",
            leader_display_name: str = "",
            leader_desc: str = "",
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
            on_team_build_failed: Optional async callback fired when a
                ``build_team`` call fails (any exception escaping the
                build). Fired by the tool wrapper via
                ``notify_build_failed`` before the failure is returned to
                the tool boundary as ``ToolOutput(success=False)`` (the
                boundary renders it as an LLM-facing tool message), so the
                hosting TeamAgent can latch the failure and surface it as a
                degraded stream warning at round-chain end. The latch is
                cleared by ``on_team_built`` when a later retry succeeds.
            on_team_build_recovered: Optional async callback fired when a
                build attempt failed but the team row already exists
                (half-built path) — clears any stale never-built latch.
            on_member_started: Optional async callback that launches the agent
                process for one member name. Supplied by the hosting
                ``TeamAgent`` (leader side only) and consumed by
                ``autostart_unstarted``; leaving it None turns every
                auto-start into a no-op, which is what an external
                (out-of-process) backend wants — it has no process to spawn.
            leader_prompt: The leader's private prompt (``LeaderSpec.prompt``
                via ``ctx.prompt``). Persisted on the leader's DB row at
                ``build_team`` so cold-recovery — which rebuilds the leader
                context from the DB — restores the same private prompt.
            leader_display_name: Leader display identity from the runtime
                context (``ctx.display_name``). Baseline for leader
                (re)registration; ``build_team`` overrides it with its
                explicit LLM-filled arg when present.
            leader_desc: Leader description from the runtime context
                (``ctx.desc``), same override rule as ``leader_display_name``.
        """
        self.team_name = team_name
        self.member_name = member_name
        self.is_leader = is_leader
        self.leader_member_name = str(leader_member_name or (member_name if is_leader else "")).strip()
        # Lazily-resolved leader name for members that were not handed one at
        # construction. The leader is fixed for a team's life, so the DB row is
        # queried once and cached. See ``resolve_leader_member_name``.
        self._leader_name_cache: str | None = None
        self.db = db
        self.messager = messager
        self.teammate_mode = teammate_mode
        self.predefined_members = predefined_members or []
        self._allocate_model_config = model_config_allocator
        self.leader_allocation = leader_allocation
        # Leader's private prompt (LeaderSpec.prompt via ctx.prompt). Persisted
        # on the leader's DB row at build_team so cold-recovery, which rebuilds
        # the leader context from the DB, restores the same private prompt.
        self._leader_prompt = leader_prompt
        # Leader identity from the runtime context (ctx.display_name/desc for
        # the leader role). Injected at construction so leader (re)registration
        # never depends on a prior build_team call having run.
        self.leader_display_name = leader_display_name or ""
        self.leader_desc = leader_desc or ""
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
        # Fired once on the build_team / clean_team success paths so the
        # hosting TeamAgent can persist DB lifecycle state and latch
        # state.team_cleaned deterministically inside the leader's round.
        self._on_before_team_cleaned = on_before_team_cleaned
        self._on_team_cleaned = on_team_cleaned
        self._on_team_built = on_team_built
        self._on_team_build_failed = on_team_build_failed
        self._on_team_build_recovered = on_team_build_recovered
        # Consecutive build_team failure counter for the circuit breaker
        # (see the ``build_circuit_open`` property below).
        self._consecutive_build_failures = 0
        self._last_build_error: str | None = None
        # Separate streak for "outcome undeterminable" attempts (probe read
        # failed) — see ``_BUILD_UNKNOWN_THRESHOLD``.
        self._consecutive_build_unknown = 0
        self._last_unknown_error: str | None = None
        self._last_build_unknown_at: float | None = None
        # Instance copies so tests (and future config) can shrink the
        # threshold / cooldown without touching the module constants; both
        # knobs of the same brake stay symmetric.
        self._build_unknown_threshold = _BUILD_UNKNOWN_THRESHOLD
        self._build_unknown_cooldown_s = _BUILD_UNKNOWN_COOLDOWN_SECONDS
        # Spawns one member's agent process. The single injection point for
        # every auto-start path that goes through ``autostart_unstarted``.
        self._on_member_started = on_member_started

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
        # Per-human-agent callback fired by the leader's dispatcher when
        # a team-side message reaches the avatar — see
        # ``register_human_agent_inbound`` for the registration surface.
        # Holds raw callables (not wrapped) so the dispatcher can decide
        # async vs sync invocation at call time.
        self._human_agent_inbound_callbacks: dict[str, Any] = {}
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
        self._external_cli_specs: dict[str, str] = {}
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
            member_reviver=member_reviver,
        )
        # Autonomous review rounds have no scheduler to flag a round whose
        # reviewers all became unusable; the task manager escalates through
        # the durable mailbox, which exists only after this point.
        self.task_manager.set_message_manager(self.message_manager)

        # Filesystem paths to remove when the team is cleaned.
        # Populated by the hosting TeamAgent once the actual (possibly
        # user-customized) workspace / member-workspace directories are
        # resolved, so ``clean_team`` wipes the real locations instead of
        # only the default ones.
        self._cleanup_paths: set[str] = set()

        team_logger.info(f"AgentTeam manager initialized for {team_name}, member={member_name}")

    def register_cleanup_path(self, path: Optional[str]) -> None:
        """Register a filesystem path to remove on ``clean_team``.

        Accepts absolute directory paths. No-ops for empty or None input.
        Idempotent: the same path is only stored once.
        """
        if not path:
            return
        self._cleanup_paths.add(str(Path(path).expanduser()))

    async def _remove_cleanup_paths(self) -> None:
        """Remove every registered cleanup path with ``shutil.rmtree``.

        Sorts paths by depth (deepest first) so that a parent directory
        and its descendants both get removed cleanly even if the caller
        registered overlapping entries.  Failures are logged and do not
        abort the overall cleanup.
        """
        if not self._cleanup_paths:
            return

        ordered = sorted(
            self._cleanup_paths,
            key=lambda p: len(Path(p).parts),
            reverse=True,
        )
        for raw in ordered:
            target = Path(raw)
            if not target.is_dir():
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
            role: TeamRole = TeamRole.TEAMMATE,
            isolation: Optional[str] = None,
            cli_agent: Optional[str] = None,
            permissions_override: Optional[dict[str, str]] = None,
            skip_team_exists: bool = False,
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
            role: ``TeamRole`` enum value persisted on the member row.
                Defaults to ``TEAMMATE`` for the ordinary teammate
                spawn paths; ``spawn_human_agent`` overrides with
                ``HUMAN_AGENT`` so the role survives cold recovery.
            cli_agent: External CLI backend name for external members.
                Persisted so stopped or cold-recovered teams can rebuild
                member runtime routing without relying on process memory.
            permissions_override: Flat ``{tool_name: level_string}`` dict
                from ``spawn_teammate.permissions``.  Only tightening
                rules are valid (see ``narrow_permissions``).  Persisted
                as JSON on the member row so it survives process restarts.
            skip_team_exists: Set only by ``build_team``: the team row was
                created moments earlier in the same call stack, so the
                existence probe is guaranteed True and each one costs a
                shared read-pool checkout — on the concurrent-assembly
                burst (4 teams × N+1 members) those checkouts queue behind
                every other reader and help push the 30s session watchdog
                over the line. The FK on ``team_member.team_name`` still
                rejects a member insert against a missing team
                (``create_member`` returns False), so skipping the probe
                only changes the failure text in a pathological
                deleted-mid-build race.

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

        if not skip_team_exists and not await self.db.team.team_exists(self.team_name):
            return MemberOpResult.fail(
                f"Team {self.team_name} does not exist; call build_team first"
            )

        from openjiuwen.agent_teams.tools.member_options import build_member_options

        options = build_member_options(
            model_ref=allocation.to_db_ref() if allocation is not None else None,
            cli_agent=cli_agent,
            worktree_isolation=isolation,
            permissions_override=permissions_override,
        )

        success = await self.db.member.create_member(
            member_name=member_name,
            team_name=self.team_name,
            display_name=display_name,
            agent_card=agent_card.model_dump_json(),
            status=status,
            role=role.value,
            desc=desc,
            execution_status=execution_status,
            mode=mode.value,
            prompt=prompt,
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

    async def set_member_status(
            self,
            member_name: str,
            new_status: MemberStatus,
            *,
            allowed_from: Optional[set[str]] = None,
    ) -> bool:
        """Persist a member status change AND publish MemberStatusChangedEvent.

        Same semantics as ``TeamMemberHandle.update_status`` (read old → DAO write
        with transition validation → publish on success), for call sites that hold
        only the backend: spawn retry exhaustion (ERROR), session-switch
        normalization (ERROR), kernel pause/stop marking (PAUSED/STOPPED). Those
        used to write the DAO directly, so no status_changed event was emitted and
        frontends only learned about ERROR/PAUSED at the next snapshot poll.
        Event publish failure is logged but does not affect the write result.

        Args:
            member_name: Member whose status changes.
            new_status: Target status.
            allowed_from: Optional CAS guard: when given, the write applies
                only while the row's current status is one of these values
                (single conditional UPDATE). Pass it from writers that do
                not own the row — e.g. the unhealthy-recovery normalization,
                which runs on its own task and must not overwrite a
                PAUSED/STOPPED the leader just wrote.
        """
        old = await self.db.member.get_member_status(self.team_name, member_name)
        if old is None:
            return False
        if old == new_status.value:
            return True
        if allowed_from is None:
            success = await self.db.member.update_member_status(
                member_name, self.team_name, new_status.value
            )
        else:
            # old 只用于日志/事件；并发防护在 WHERE status IN (...) 里——
            # 读后若权威方改了状态，条件 UPDATE 落空而不是覆盖。
            success = await self.db.member.update_member_status_if_in(
                member_name,
                self.team_name,
                tuple(allowed_from),
                new_status.value,
            )
        if not success:
            return False
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MemberStatusChangedEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                        old_status=old,
                        new_status=new_status.value,
                    )
                ),
            )
        except Exception as e:
            team_logger.error(
                "Failed to publish member status changed event for {}: {}",
                member_name, e,
            )
        return True

    async def startup(
            self,
            on_created: Callable[[str], Awaitable[None]],
    ) -> list[str]:
        """Start all unstarted members.

        Finds every member whose status is UNSTARTED and starts
        each via startup_member (which uses STARTING CAS guard).
        On spawn failure, startup_member rolls back STARTING→UNSTARTED
        and re-raises.

        Per-member fault tolerant: a member that fails to spawn is
        logged, left rolled back to UNSTARTED (so a later startup pass
        can retry it), and skipped — it never aborts the loop. Every
        caller of this funnel (send_message auto-start, interact
        broadcast, create_task autostart) wants best-effort semantics:
        the work at hand (a message, a task) must still land for the
        members that did start, and one broken member must not silence
        the team's whole communication channel.

        Args:
            on_created: Callback that receives a member_name and
                launches the corresponding agent process.

        Returns:
            List of member_names that were started.
        """
        unstarted = await self.db.member.get_team_members(self.team_name, status=MemberStatus.UNSTARTED)
        started: list[str] = []
        for member in unstarted:
            try:
                await self.startup_member(member.member_name, on_created)
            except Exception as e:
                team_logger.exception(
                    "startup: failed to start member {} (left UNSTARTED for retry): {}",
                    member.member_name, e,
                )
                continue
            started.append(member.member_name)
        return started

    async def autostart_unstarted(self) -> list[str]:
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

        Returns:
            The member names started by this call; empty when there was
            nothing to start or this backend does not own spawning.
        """
        if not self.is_leader or self._on_member_started is None:
            return []
        return await self.startup(on_created=self._on_member_started)

    async def autostart_member(self, member_name: str) -> bool:
        """Start one UNSTARTED member using the injected spawn callback.

        Single-member companion to ``autostart_unstarted`` for the
        assignment path: ``update_task(assignee=...)`` hands work to one
        specific member, so only that member needs to exist — starting
        the whole roster would spawn teammates the leader never
        addressed. An assigned-but-never-started member is otherwise a
        structural dead end: the assignment event has no subscriber and
        the member-side stale self-check requires a running kernel. The
        leader-side stale-pending sweep does cover it as its
        "assigned-but-never-started" slice, but only as a delayed,
        leader-driven prompt (``send_message`` retry or ``update_task``) —
        starting the member here is what turns that reminder into action
        at assignment time.

        Same guards as ``autostart_unstarted`` (leader-only,
        callback-gated); the UNSTARTED→STARTING CAS in ``startup_member``
        makes repeated or concurrent calls idempotent.

        Args:
            member_name: The member to start when still UNSTARTED.

        Returns:
            True if this call started the member; False when the member
            was already started/starting or this backend does not own
            spawning.
        """
        if not self.is_leader or self._on_member_started is None:
            return False
        return await self.startup_member(member_name, self._on_member_started)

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
            member_name, self.team_name, MemberStatus.UNSTARTED, MemberStatus.STARTING,
        )
        if not transitioned:
            return False

        try:
            await self._spawn_and_publish(member_name, on_created)
        except Exception:
            await self.db.member.try_transition_member_status(
                member_name, self.team_name, MemberStatus.STARTING, MemberStatus.UNSTARTED,
            )
            raise

        return True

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
        member_data = await self.db.member.get_member(member_name, self.team_name)
        if member_data is None:
            team_logger.error(f"Member {member_name} not found in team {self.team_name}")
            return False

        # DB message (protocol=json): carries detailed approval data for
        # teammate to read when resuming from interrupt.  This is the
        # fallback delivery path if the pub-sub event is lost.
        approval_payload = json.dumps({
            "type": "tool_approval_result",
            "tool_call_id": tool_call_id,
            "approved": approved,
            "feedback": feedback or "",
            "auto_confirm": auto_confirm,
        })
        await self.message_manager.send_message(
            content=approval_payload,
            to_member_name=member_name,
            protocol="json",
        )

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
            active_tasks = [_ for _ in owned_tasks if _.status in active_statuses]
            if active_tasks:
                task_ids = ", ".join(_.task_id for _ in active_tasks)
                return MemberOpResult.fail(
                    t("team.shutdown_human_active_tasks",
                      member_name=member_name, count=str(len(active_tasks)), task_ids=task_ids)
                )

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
        # Team leader only sets member status and notifies member via message and event
        msg_id = await self.message_manager.send_message(
            content=t("team.shutdown_request_content"),
            to_member_name=member_name,
        )
        if not msg_id:
            team_logger.warning(f"Failed to send shutdown request message to member {member_name}")

        # Publish shutdown event (for cross-process notification to member)
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MemberShutdownEvent(
                        team_name=self.team_name,
                        member_name=member_name,
                        force=force,
                    )
                ),
            )
            team_logger.debug(f"Member shutdown event published: {member_name}")
        except Exception as e:
            team_logger.error(f"Failed to publish member shutdown event for {member_name}: {e}")

        team_logger.info(f"Shutdown request sent to member {member_name}")
        return MemberOpResult.success()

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
            content=t("team.cancel_request_content"), to_member_name=member_name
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

        # Notify the hosting TeamAgent as soon as the DB row is gone so
        # the checkpoint mirrors the durable source of truth before any
        # best-effort filesystem cleanup or event publishing.
        if self._on_team_cleaned is not None:
            try:
                await self._on_team_cleaned()
            except Exception as e:
                team_logger.error(f"on_team_cleaned callback failed for team {self.team_name}: {e}")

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
        return await self.db.member.get_member(member_name, self.team_name)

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
        return [member for member in members if member.member_name != self.member_name]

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
        return await self.db.team.get_team(self.team_name)

    async def is_team_completed(self) -> Optional[TeamCompletionSnapshot]:
        """Evaluate whether the whole team has reached a completed state.

        Returns a snapshot only when all three conditions hold at once,
        checked in order task -> member -> message:
            1. At least one task exists and every task is terminal
               (``TASK_TERMINAL_STATUSES``).
            2. Every member -- including the leader -- is in a settled
               status (``MEMBER_SETTLED_STATUSES``).
            3. No unread message is left for a reachable member,
               broadcasts included. Messages addressed to members with no
               runtime (``SHUTDOWN`` / ``UNSTARTED`` / ``STOPPED``) do not
               block: those members cannot drain their mailbox, and waiting
               on them would deadlock completion forever.

        Read-only; safe to call repeatedly. Queries the member DAO directly
        so the leader itself is part of the roster check (``list_members``
        excludes the calling member).

        Returns:
            A ``TeamCompletionSnapshot`` when the team is complete,
            otherwise ``None``.
        """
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

        if await self.message_manager.has_blocking_unread_messages(
                include_broadcast=True
        ):
            team_logger.debug(
                "[TeamBackend] completion blocked by reachable unread messages: "
                "team=%s", self.team_name,
            )
            return None

        return TeamCompletionSnapshot(member_count=len(members), task_count=len(tasks))

    async def get_team_updated_at(self) -> int:
        """Probe ``team_info.updated_at`` for change detection.

        Cheap single-column SELECT used by prompt-section caches to
        decide whether to refetch full team metadata.

        Returns:
            Last update timestamp (ms), or ``0`` when missing.
        """
        return await self.db.team.get_team_updated_at(self.team_name)

    async def get_members_max_updated_at(self) -> int:
        """Probe MAX(``team_member.updated_at``) for the team.

        Returns:
            Largest member update timestamp (ms), or ``0`` when no
            members exist.  Status / execution_status updates do not
            bump this value -- only roster mutations do.
        """
        return await self.db.member.get_members_max_updated_at(self.team_name)

    async def get_team_activity_probe(self) -> tuple[int, int] | None:
        """单连接取 team_info 与成员花名册的两个 mtime 探针。

        替代「``get_team_updated_at`` + ``get_members_max_updated_at`` 两次
        独立 checkout」——team-context 提示词段每成员每轮都要探一次，合并
        后读连接占用减半。瞬时失败（锁竞争/读池超时）经重试后返回
        ``None``——调用方按 fail-open 跳过本轮刷新，不让一次瞬时读失败
        炸掉成员回合。

        Returns:
            ``(team_updated_at_ms, members_max_updated_at_ms)``；重试耗尽
            返回 ``None``。
        """
        return await self.db.get_team_activity_probe(self.team_name)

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
        Each cancelled task emits a targeted ``TASK_CANCELLED`` event carrying
        its assignee; no team-wide mailbox broadcast is sent. A broadcast would
        be persisted for every roster member — including UNSTARTED/STOPPED
        members with no consumer — and permanently block team completion.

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

        team_logger.info(f"Cancelled {len(cancelled_tasks)} tasks in team {self.team_name}")
        return len(cancelled_tasks)

    async def notify_build_failed(self, error: str) -> None:
        """Fire the ``on_team_build_failed`` callback for a failed build_team.

        Called by the build_team tool wrapper when ``build_team`` raises,
        before the failure is returned to the tool boundary as
        ``ToolOutput(success=False)``. The tool boundary renders tool
        failures as LLM-facing tool messages, so without this side channel a
        failed build is invisible outside the round; the hosting TeamAgent
        latches it and the leader's StreamController surfaces it as a
        degraded task_failed chunk (warning semantics, not a round-failing
        terminal error) when the round chain settles. Callback errors are
        logged and swallowed — reporting must never mask the original build
        failure.
        """
        if self._on_team_build_failed is None:
            return
        try:
            await self._on_team_build_failed(error)
        except Exception as e:
            team_logger.error(f"on_team_build_failed callback failed for team {self.team_name}: {e}")

    async def notify_build_recovered(self) -> None:
        """Fire the ``on_team_build_recovered`` callback (half-built path).

        Called by the build_team tool wrapper when a build attempt failed
        but the team row already exists (half-built: the team is usable —
        only member registration is incomplete). Any earlier never-built
        latch is then stale: the degraded alert would contradict the
        "team exists, continue" guidance. Callback errors are logged and
        swallowed, mirroring ``notify_build_failed``.
        """
        if self._on_team_build_recovered is None:
            return
        try:
            await self._on_team_build_recovered()
        except Exception as e:
            team_logger.error(f"on_team_build_recovered callback failed for team {self.team_name}: {e}")

    # build_team circuit breaker (degrade-to-solo)
    # The tool boundary feeds build failures back to the LLM as tool
    # messages, and a cooperative LLM retries build_team indefinitely inside
    # one never-ending round. The breaker bounds the loop: after
    # ``_BUILD_CIRCUIT_THRESHOLD`` consecutive failures the circuit opens and
    # the tool wrapper refuses further calls fast (no DB hit) with an
    # explicit degrade-to-solo instruction, so the round can finish
    # naturally with a leader-solo deliverable. The counter lives here (not
    # on the tool/rail instance) so it survives rail/tool rebuilds within
    # the session; a process restart resets it, which is correct — a fresh
    # runtime deserves fresh attempts.
    #
    # Success path: ``build_team`` resets the counter itself (see the end of
    # ``build_team``), so a recovered build re-arms the breaker.

    @property
    def build_circuit_open(self) -> bool:
        """True once build_team has failed ``_BUILD_CIRCUIT_THRESHOLD`` times in a row."""
        return self._consecutive_build_failures >= _BUILD_CIRCUIT_THRESHOLD

    def note_build_failure(self, error: str) -> None:
        """Record one consecutive build_team failure (called by the tool wrapper)."""
        self._consecutive_build_failures += 1
        self._last_build_error = error

    @property
    def build_state_unknown_exhausted(self) -> bool:
        """True once the failure-state probe failed ``_BUILD_UNKNOWN_THRESHOLD``
        times in a row. NOT a failure count — the circuit breaker stays closed
        for these (state undeterminable ≠ confirmed-not-built).
        """
        return self._consecutive_build_unknown >= self._build_unknown_threshold

    def note_build_unknown(self, error: str) -> None:
        """Record one attempt whose build state could not be determined."""
        self._consecutive_build_unknown += 1
        self._last_unknown_error = error
        self._last_build_unknown_at = time.monotonic()

    def reset_build_unknown(self) -> None:
        """Clear the unknown-state streak after any determinate outcome
        (success / confirmed-not-built / partial-built).
        """
        self._consecutive_build_unknown = 0
        self._last_unknown_error = None
        self._last_build_unknown_at = None

    @property
    def build_unknown_cooldown_elapsed(self) -> bool:
        """True when the unknown-state brake's cooldown has run out — the
        tool wrapper then allows one half-open attempt (see
        ``_BUILD_UNKNOWN_COOLDOWN_SECONDS``).
        """
        if self._last_build_unknown_at is None:
            return True
        return (
                time.monotonic() - self._last_build_unknown_at
                >= self._build_unknown_cooldown_s
        )

    @property
    def build_unknown_cooldown_seconds(self) -> float:
        """Cooldown length handed to the degrade copy (seconds)."""
        return self._build_unknown_cooldown_s

    @property
    def consecutive_build_unknown(self) -> int:
        return self._consecutive_build_unknown

    @property
    def last_unknown_error(self) -> str:
        """The most recent undeterminable-attempt text (for exhausted messages)."""
        return self._last_unknown_error or "unknown"

    @property
    def consecutive_build_failures(self) -> int:
        return self._consecutive_build_failures

    @property
    def last_build_error(self) -> str:
        """The most recent build_team failure text (for circuit-open messages)."""
        return self._last_build_error or "unknown"

    async def build_team(
            self,
            display_name: str,
            desc: str,
            leader_display_name: str,
            leader_desc: str,
            overrides: Optional[CapabilityOverrides] = None,
    ):
        """Create a team and register the leader as a member.

        Creates team in database, writes the leader into the member table,
        then publishes TeamEvent.Created.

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
        """
        enable_hitt = overrides.enable_hitt if overrides is not None else None
        enable_bridge = overrides.enable_bridge if overrides is not None else None
        enable_task_verification = overrides.enable_task_verification if overrides is not None else None
        # Step A: enforce spec ceiling
        if enable_hitt is True and not self._spec_enable_hitt:
            from openjiuwen.core.common.exception.codes import StatusCode
            from openjiuwen.core.common.exception.errors import raise_error

            raise_error(
                StatusCode.AGENT_TEAM_CONFIG_INVALID,
                reason=(
                    "build_team(enable_hitt=True) requires TeamAgentSpec.enable_hitt=True "
                    "(capability ceiling). Spec has enable_hitt=False — cannot enable HITT "
                    "at build_team time."
                ),
            )
        if enable_bridge is True and not self._spec_enable_bridge:
            from openjiuwen.core.common.exception.codes import StatusCode
            from openjiuwen.core.common.exception.errors import raise_error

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
        effective_task_verification = (
            self._spec_enable_task_verification
            if enable_task_verification is None
            else enable_task_verification
        )
        self._enable_task_verification = effective_task_verification

        # Create team in database. dispatch_mode is recorded from the spec
        # (informational — the spec is the runtime source of truth, F_62);
        # the effective verification flag is persisted alongside.
        team_name = self.team_name
        leader_member_name = self.member_name
        # Retain the leader identity args for half-built reconciliation: the
        # leader row is registered earlier than any teammate and is the first
        # write after create_team, so its failure is exactly the case a later
        # build_team retry cannot repair without these values.
        # build_team's explicit args win over the ctx defaults injected at
        # construction: they are what the intended leader row would carry, and
        # leader (re)registration must stay byte-identical to the first try.
        self.leader_display_name = leader_display_name
        self.leader_desc = leader_desc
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

        # 成员注册失败统一累积、尾段（_on_team_built / TeamCreatedEvent /
        # 熔断复位）照跑，最后一次性上抛：循环内立即 raise 会中断其余成员
        # 注册，并把团队行留着——工具层会按"半建成"告知模型团队可用，
        # 而 scheduled 团队的调度器装载与 created 事件都被跳过，二者
        # 自相矛盾。累积后上抛，缺失成员名称随异常文案进入 partial_built
        # 提示，模型可如实告知用户花名册不完整。
        registration_failures: list[str] = []

        async def _record_registration(
                label: str,
                registration: Awaitable[MemberOpResult],
        ) -> None:
            """登记单个成员的注册结果：not ok 与异常一律累积，不中断整批。

            spawn_member 内部有裸读（get_member）与仅吞 IntegrityError 的
            写（create_member），读池超时/锁异常会直接抛出——逃出循环即
            "剩余成员不注册 + 尾段跳过 + 工具层仍按 partial_built 宣告团队
            可用"的矛盾态在异常路径上复发。
            """
            try:
                result = await registration
            except Exception as exc:
                registration_failures.append(
                    f"{label}: {type(exc).__name__}: {exc}"
                )
                return
            if not result.ok:
                registration_failures.append(f"{label}: {result.reason}")

        # Register leader as a member — starts busy/running immediately.
        # Parameters come from the single registration source shared with
        # half-built reconciliation, so the two paths cannot drift apart.
        await _record_registration(
            f"leader {leader_member_name}",
            self.spawn_member(**self._leader_registration()),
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
            allocation = self._allocate_model_config(member_spec.model_name) if self._allocate_model_config else None
            # 不在循环内 raise：注册异常/失败都累积，其余成员继续注册，
            # 汇总到结尾统一上抛。
            await _record_registration(
                f"predefined member {member_spec.member_name}",
                self.spawn_member(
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
                    skip_team_exists=True,
                ),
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
        # build_team time, all predefined HUMAN_AGENT specs are skipped
        # (the ceiling itself stays open per the spec, but this run
        # declined to engage HITT).
        human_specs = [m for m in self.predefined_members if m.role_type == TeamRole.HUMAN_AGENT]
        if effective_enable_hitt:
            for human_spec in human_specs:
                await _record_registration(
                    f"human agent {human_spec.member_name}",
                    self.spawn_human_agent(
                        member_name=human_spec.member_name,
                        display_name=human_spec.display_name,
                        desc=human_spec.desc,
                        prompt=human_spec.prompt,
                        skip_team_exists=True,
                    ),
                )
        elif human_specs:
            team_logger.warning(
                "Skipped %d predefined HUMAN_AGENT(s) for team %s because "
                "build_team(enable_hitt=False) overrode the spec capability",
                len(human_specs),
                team_name,
            )

        if self._on_team_built is not None:
            try:
                await self._on_team_built()
            except Exception as e:
                team_logger.error(f"on_team_built callback failed for team {team_name}: {e}")

        # Build succeeded — re-arm the circuit breaker (a recovered build
        # proves the failure was transient) and clear the unknown streak
        # (the state is now determinate).
        self._consecutive_build_failures = 0
        self._last_build_error = None
        self.reset_build_unknown()

        # Publish team created event
        session_id = get_session_id()
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TEAM.build(session_id, team_name),
                message=EventMessage.from_event(
                    TeamCreatedEvent(
                        team_name=team_name,
                        display_name=display_name,
                        leader_member_name=leader_member_name,
                        created=TeamDatabase.get_current_time(),
                    )
                ),
            )
            team_logger.debug(f"Team created event published: {team_name}")
        except Exception as e:
            team_logger.error(f"Failed to publish team created event for {team_name}: {e}")

        # 尾段已完成（调度器装载/事件发布/熔断复位），此时再统一上抛：
        # 团队行与可用的部分花名册都在，工具层按"半建成"收口，文案携带
        # 逐成员失败原因；不能在此前 raise，否则收尾被跳过的状态冲突即
        # 五轮检视指认的回归。
        if registration_failures:
            summary = "; ".join(registration_failures)
            team_logger.error(
                "[TeamBackend] Team %s created but %d member registration(s) failed: %s",
                team_name,
                len(registration_failures),
                summary,
            )
            raise RuntimeError(f"Failed to register team members: {summary}")

        team_logger.info(f"Team {team_name} created successfully")

    def _predefined_spawn_plan(self) -> list[TeamMemberSpec]:
        """Predefined specs that must be registered under the current flags.

        Mirrors the ``build_team`` registration filter: HUMAN_AGENT specs only
        when HITT is engaged, BRIDGE_AGENT specs only when the bridge
        capability is on. Shared with ``reconcile_predefined_members`` so a
        recovery run cannot register a different roster than the original
        build would have.
        """
        plan: list[TeamMemberSpec] = []
        for spec in self.predefined_members:
            if spec.role_type == TeamRole.HUMAN_AGENT:
                if self._enable_hitt:
                    plan.append(spec)
                continue
            if isinstance(spec, BridgeMemberSpec) and not self._enable_bridge:
                continue
            plan.append(spec)
        return plan

    async def _spawn_predefined_spec(self, spec: TeamMemberSpec) -> MemberOpResult:
        """Register one predefined member (teammate / human) idempotently.

        The caller is responsible for roster de-duplication; this method maps
        a spec onto the same registration parameters ``build_team`` uses, so
        late registration (reconcile) is indistinguishable from initial one.
        """
        if spec.role_type == TeamRole.HUMAN_AGENT:
            return await self.spawn_human_agent(
                member_name=spec.member_name,
                display_name=spec.display_name,
                desc=spec.desc,
                prompt=spec.prompt,
                skip_team_exists=True,
            )
        member_card = AgentCard(
            id=f"{self.team_name}_{spec.member_name}",
            name=spec.display_name,
            description=spec.desc,
        )
        allocation = (
            self._allocate_model_config(spec.model_name)
            if self._allocate_model_config
            else None
        )
        return await self.spawn_member(
            member_name=spec.member_name,
            display_name=spec.display_name,
            agent_card=member_card,
            desc=spec.desc,
            prompt=spec.prompt,
            status=MemberStatus.UNSTARTED,
            execution_status=ExecutionStatus.IDLE,
            mode=self.teammate_mode,
            allocation=allocation,
            role=spec.role_type,
            # 与 build_team 的注册点同参：团队行已存在，逐成员探针是
            # 纯冗余读池 checkout（补齐路径恰在 DB 受压时使用）。
            skip_team_exists=True,
        )

    def expected_member_count(self) -> int:
        """Size of the roster a completed ``build_team`` must have produced."""
        plan = self._predefined_spawn_plan()
        return len(plan) + (1 if self.leader_member_name else 0)

    def _leader_registration(self) -> dict[str, Any]:
        """Registration parameters for the leader's own member row.

        Single source of truth for the initial ``build_team`` write and for
        half-built reconciliation — "restored leader == originally intended
        leader" is guaranteed by construction instead of by comment.
        """
        display_name = self.leader_display_name or self.leader_member_name
        desc = self.leader_desc or ""
        return {
            "member_name": self.leader_member_name,
            "display_name": display_name,
            "agent_card": AgentCard(
                id=f"{self.team_name}_{self.leader_member_name}",
                name=display_name,
                description=desc,
            ),
            "desc": desc,
            "prompt": self._leader_prompt,
            "status": MemberStatus.BUSY,
            "execution_status": ExecutionStatus.RUNNING,
            "mode": MemberMode.BUILD_MODE,
            "allocation": self.leader_allocation,
            "skip_team_exists": True,
        }

    async def _restore_leader_member(self) -> MemberOpResult:
        """Register the leader's own row for a half-built team.

        The leader runtime is already live (it is the caller); only its
        persisted identity row is missing, so this reuses the exact
        registration used by ``build_team``.
        """
        return await self.spawn_member(**self._leader_registration())

    async def _leader_restore_blocker(self, team: Any | None) -> str | None:
        """Refuse leader restore when the persisted team row disagrees.

        ``team_info.leader_member_name`` is the team's durability record; a
        mismatch (session rebind / rename / manual edit) means restoring the
        caller would silently rewrite another leader's roster. ``team`` is the
        row the caller already probed (the tool boundary read it to classify
        the half-built state); direct callers may pass ``None`` to read it
        here. Transient read failures do not block recovery — the caller only
        reaches here after a positive team-row probe.
        """
        if team is None:
            try:
                team = await self.db.team.get_team(self.team_name)
            except Exception as e:  # noqa: BLE001 - transient read, do not block
                team_logger.warning(
                    "[TeamBackend] reconcile_predefined_members: team row read "
                    "failed before leader restore (%s); proceeding: %s",
                    type(e).__name__,
                    e,
                )
                return None
        if team is None:
            return "team row missing"
        stored = str(getattr(team, "leader_member_name", "") or "").strip()
        if stored and stored != self.leader_member_name:
            return (
                f"team row leader is {stored!r}, "
                f"not {self.leader_member_name!r}"
            )
        return None

    async def _reconcile_leader(
            self,
            report: MemberReconcileReport,
            present: set[str],
            team: Any | None,
    ) -> int:
        """Restore the leader row when absent; return its roster contribution."""
        if not self.leader_member_name:
            return 0
        if self.leader_member_name in present:
            return 1
        blocker = await self._leader_restore_blocker(team)
        if blocker is not None:
            report.failed.append(
                MemberRestoreFailure(
                    self.leader_member_name,
                    f"restore skipped — {blocker}",
                )
            )
            return 0
        try:
            result = await self._restore_leader_member()
        except Exception as e:  # noqa: BLE001 - collected in report
            team_logger.warning(
                "[TeamBackend] reconcile_predefined_members: leader restore "
                "failed for team %s: %s",
                self.team_name,
                e,
            )
            report.failed.append(
                MemberRestoreFailure(
                    self.leader_member_name,
                    f"{type(e).__name__}: {e}",
                )
            )
            return 0
        if not result.ok:
            report.failed.append(
                MemberRestoreFailure(self.leader_member_name, result.reason)
            )
            return 0
        report.created.append(self.leader_member_name)
        team_logger.info(
            "[TeamBackend] reconcile_predefined_members: leader row restored "
            "for team %s",
            self.team_name,
        )
        return 1

    async def reconcile_predefined_members(
            self,
            *,
            team: Any | None = None,
    ) -> MemberReconcileReport:
        """Register predefined members missing from the persisted roster.

        Recovery path for a ``build_team`` that persisted the team row but
        failed mid-registration (e.g. a DB read watchdog trip): reads the
        roster, first restores the leader's own row when it is missing (the
        leader is the first member write after ``create_team``, so its failure
        is the earliest half-built shape), then diffs the rest against
        ``_predefined_spawn_plan`` and registers each missing member through
        the same path ``build_team`` uses. Idempotent — re-running after a
        partial success only fills the remaining gaps.

        Args:
            team: The ``team_info`` row the caller already probed to classify
                the half-built state. Reusing it avoids a second read on the
                recovery path; ``None`` makes this method read the row itself.

        Never raises: roster-read and per-member failures are collected in the
        report so the caller can decide whether the team is usable. Registration
        failures are logged as warnings (the tool boundary surfaces the report
        to the LLM).

        Returns:
            ``MemberReconcileReport`` with expected/present counts and the
            per-member created/failed lists.
        """
        report = MemberReconcileReport()
        plan = self._predefined_spawn_plan()
        report.expected = len(plan) + (1 if self.leader_member_name else 0)
        try:
            rows = await self.db.member.get_team_members(self.team_name)
        except Exception as e:  # noqa: BLE001 - recovery probe must not raise
            team_logger.warning(
                "[TeamBackend] reconcile_predefined_members: roster read failed "
                "for team %s: %s",
                self.team_name,
                e,
            )
            report.failed.append(
                MemberRestoreFailure(
                    "roster",
                    f"{type(e).__name__}: {e}",
                )
            )
            return report

        present = {row.member_name for row in rows}
        # leader 行是 create_team 后的第一笔成员写，也是半建成的第一个失败点；
        # 补齐它才算真正恢复团队（否则 expected 含 leader、present 永远差一）。
        report.present += await self._reconcile_leader(report, present, team)
        for spec in plan:
            if spec.member_name in present:
                report.present += 1
                continue
            try:
                result = await self._spawn_predefined_spec(spec)
            except Exception as e:  # noqa: BLE001 - one member must not abort the rest
                team_logger.warning(
                    "[TeamBackend] reconcile_predefined_members: spawn %s "
                    "failed for team %s: %s",
                    spec.member_name,
                    self.team_name,
                    e,
                )
                report.failed.append(
                    MemberRestoreFailure(
                        spec.member_name,
                        f"{type(e).__name__}: {e}",
                    )
                )
                continue
            if result.ok:
                report.created.append(spec.member_name)
                report.present += 1
            else:
                report.failed.append(
                    MemberRestoreFailure(spec.member_name, result.reason)
                )

        if report.created:
            team_logger.info(
                "[TeamBackend] reconcile_predefined_members: registered %d "
                "missing member(s) for team %s: %s",
                len(report.created),
                self.team_name,
                ", ".join(report.created),
            )
        if report.failed:
            team_logger.warning(
                "[TeamBackend] reconcile_predefined_members: team %s still "
                "incomplete (expected=%d present=%d): %s",
                self.team_name,
                report.expected,
                report.present,
                report.failure_summary(),
            )
        return report

    async def spawn_human_agent(
            self,
            *,
            member_name: str,
            display_name: Optional[str] = None,
            desc: Optional[str] = None,
            prompt: Optional[str] = None,
            skip_team_exists: bool = False,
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
            skip_team_exists: Forwarded to ``spawn_member``. Set only by
                ``build_team`` (the team row was created moments earlier
                in the same call stack) to skip the redundant
                ``team_exists`` read-pool checkout; the FK on
                ``team_member.team_name`` still rejects inserts for a
                missing team.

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
            skip_team_exists=skip_team_exists,
        )
        if not result.ok:
            team_logger.warning(
                "Failed to register human agent '%s' for team %s: %s",
                member_name,
                self.team_name,
                result.reason,
            )
        return result

    async def is_human_agent(self, member_name: Optional[str]) -> bool:
        """Whether ``member_name`` is a registered human-agent member.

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

    async def is_live_human_agent(self, member_name: str | None) -> bool:
        """Whether ``member_name`` is a human-agent member still on the team.

        Narrower than :meth:`is_human_agent`: a member whose status is in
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

    def is_member_exhausted(self, member_name: str) -> bool:
        """Whether ``member_name`` exhausted its budget this round.

        In-memory leader-kernel roster (not a persisted status). Members
        themselves only report their own exhaustion; a missing gate reports
        False so older/test wiring keeps its previous behavior.
        """
        task_manager = getattr(self, "task_manager", None)
        probe = getattr(task_manager, "is_member_round_exhausted", None)
        if not callable(probe):
            return False
        return probe(member_name) is True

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
                f"'{member_name}' is not a registered human-agent member; "
                f"registered members: {sorted(names)}"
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
        allocation = self._allocate_model_config(model_name) if self._allocate_model_config else None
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

    def is_external_cli_agent(self, member_name: str) -> bool:
        """Return whether ``member_name`` is driven by an external CLI."""
        return member_name in self._external_cli_specs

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

    async def spawn_external_cli_agent(
            self,
            *,
            member_name: str,
            display_name: str,
            cli_agent: str,
            desc: str = "",
            prompt: str,
            model_name: Optional[str] = None,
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
            prompt: Private system prompt the CLI adopts to act as this
                member. Required.
            model_name: Ignored for external-CLI members (the model lives in
                the external CLI); accepted for signature symmetry.

        Returns:
            ``MemberOpResult`` — failure if the backend name is unknown or the
            underlying ``spawn_member`` rejects the registration.
        """
        from openjiuwen.agent_teams.external.cli_agent.backends import available_backends, is_known_backend

        if not prompt:
            return MemberOpResult.fail("spawn_external_cli_agent requires non-empty 'prompt'")
        # Capability ceiling: the CLI kind must be pre-declared in
        # ``TeamAgentSpec.external_cli_agents`` (all launch knowledge is
        # static there; the spawn call only names the kind).
        if cli_agent not in self._external_cli_configs:
            declared = ", ".join(sorted(self._external_cli_configs)) or "<none>"
            return MemberOpResult.fail(
                f"cli_agent '{cli_agent}' is not declared in TeamAgentSpec.external_cli_agents "
                f"(declared: {declared}); add a static config entry for it first"
            )
        if not is_known_backend(cli_agent):
            return MemberOpResult.fail(f"Unknown cli_agent '{cli_agent}'; known: {', '.join(available_backends())}")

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
            role=TeamRole.TEAMMATE,
            cli_agent=cli_agent,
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
