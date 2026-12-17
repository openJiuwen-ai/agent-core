# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unified TeamAgent implementation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Optional,
)

from openjiuwen.agent_teams.agent.agent_configurator import AgentConfigurator
from openjiuwen.agent_teams.agent.coordination import (
    CoordinationKernel,
    EventBus,
)
from openjiuwen.agent_teams.agent.member import TeamMember
from openjiuwen.agent_teams.agent.member_factory import create_member_handle
from openjiuwen.agent_teams.agent.recovery_manager import RecoveryManager
from openjiuwen.agent_teams.agent.session_manager import SessionManager
from openjiuwen.agent_teams.agent.spawn_manager import SpawnManager
from openjiuwen.agent_teams.agent.state import TeamAgentState
from openjiuwen.agent_teams.agent.stream_controller import StreamController
from openjiuwen.agent_teams.interaction.payload import GodViewMessage
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.status import (
    ExecutionStatus,
    MemberStatus,
)
from openjiuwen.agent_teams.schema.team import (
    TeamMemberSpec,
    TeamRole,
    TeamRuntimeContext,
    TeamSpec,
)
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.runner.spawn.agent_config import SpawnAgentConfig
from openjiuwen.core.runner.spawn.process_manager import SpawnConfig
from openjiuwen.core.single_agent.base import BaseAgent
from openjiuwen.core.single_agent.rail.base import AgentRail

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.member_runtime import MemberRuntime
    from openjiuwen.agent_teams.interaction.payload import DeliverResult, InteractPayload
    from openjiuwen.agent_teams.models.allocator import Allocation, ModelAllocator
    from openjiuwen.agent_teams.models.pool import ModelPoolEntry
    from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager
    from openjiuwen.agent_teams.tiny_agent import TinyAgent
    from openjiuwen.harness.tools.worktree import WorktreeManager


# pylint: disable=too-many-public-methods
class TeamAgent(BaseAgent):
    """One implementation that can act as leader or teammate.

    Uses composition: wraps an internal DeepAgent instance instead of
    inheriting from it. Delegates to specialized managers for
    configuration, streaming, spawning, recovery, and session management.
    """

    def __init__(self, card):
        super().__init__(card)
        self._configurator = AgentConfigurator(card)
        self._state = TeamAgentState()

        self._spawn_manager = SpawnManager(
            state=self._state,
            configurator=self._configurator,
            team_agent_getter=lambda: self,
        )
        self._recovery_manager = RecoveryManager(
            configurator=self._configurator,
            spawn_manager=self._spawn_manager,
        )
        self._session_manager = SessionManager(
            state=self._state,
            configurator=self._configurator,
            recovery_manager=self._recovery_manager,
        )
        self._stream_controller = StreamController(
            blueprint_getter=lambda: self._configurator.blueprint,
            state=self._state,
            resources=self._configurator.resources,
            status_updater=self._update_status,
            execution_updater=self._update_execution,
            wake_mailbox_callback=self._wake_mailbox_if_interrupt_cleared,
            request_completion_poll_callback=self._request_completion_poll,
        )
        self._coordination = CoordinationKernel(self)
        # Round-budget ledger getter: None on the leader (it
        # owns the ledger via its coordination kernel); on in-process
        # teammates it is wired at spawn time to resolve the leader's
        # CURRENT ledger per tick (getter, not reference — a ledger swap on
        # a new round must never be written through a stale reference).
        self._budget_ledger_getter: Optional[Callable[[], Any]] = None
        # 成员耗尽时直报 leader kernel（inprocess spawn 时接线）
        self._exhaustion_notify: Optional[Callable[[str], None]] = None

    # ------------------------------------------------------------------
    # Properties — delegate to configurator
    # ------------------------------------------------------------------

    @property
    def blueprint(self):
        """Return the static assembly blueprint, or None before configure()."""
        return self._configurator.blueprint

    @property
    def state(self):
        """Return the mutable runtime state container."""
        return self._state

    @property
    def infra(self):
        """Return the per-process team infrastructure container."""
        return self._configurator.infra

    @property
    def resources(self):
        """Return the per-instance runtime resources container."""
        return self._configurator.resources

    @property
    def build_context(self):
        """Return the assembly BuildContext, or None before configure()."""
        harness = self.harness
        if harness is not None:
            return harness.build_context
        return None

    @property
    def tiny_agent_model_resolver(self):
        """Return the team's model-name resolver used to build tiny agents.

        Maps a ``model_name`` to a ``TeamModelConfig`` against the team model
        pool (None when no pool is configured). Ephemeral callers pass this to
        ``openjiuwen.agent_teams.tiny_agent.create_tiny_agent`` (or a preset) so a
        model name resolves the same way as for team-scoped tiny agents.
        """
        return self.infra.tiny_agent_model_resolver

    def get_tiny_agent(self, name: str) -> Optional["TinyAgent"]:
        """Get-or-create the team-scoped tiny agent declared under ``name``.

        Lazily builds it from ``TeamAgentSpec.tiny_agents[name]`` on first access,
        caches it on this agent's infra (one per name per ``TeamAgent`` — the
        infra container is process-local but not shared between agents), and
        reuses it afterwards.
        Returns None when no tiny agent is declared under ``name``. The cached
        instance is disposed when the team stops.

        Args:
            name: Logical key of the tiny agent in ``TeamAgentSpec.tiny_agents``.

        Returns:
            The cached or newly built :class:`TinyAgent`, or None if undeclared.
        """
        infra = self.infra
        existing = infra.tiny_agents.get(name)
        if existing is not None:
            return existing
        spec = self.spec
        tiny_spec = spec.tiny_agents.get(name) if spec is not None else None
        if tiny_spec is None:
            return None
        if infra.tiny_agent_model_resolver is None:
            raise_error(
                StatusCode.AGENT_TEAM_CONFIG_INVALID,
                reason=f"tiny agent '{name}' needs a team model pool to resolve model '{tiny_spec.model_name}'",
            )
        from openjiuwen.agent_teams.tiny_agent import create_tiny_agent

        language = self.blueprint.language if self.blueprint is not None else "cn"
        agent = create_tiny_agent(
            system_prompt=tiny_spec.system_prompt,
            model_name=tiny_spec.model_name,
            model_resolver=infra.tiny_agent_model_resolver,
            default_schema=tiny_spec.default_schema,
            name=tiny_spec.name,
            language=language,
            max_iterations=tiny_spec.max_iterations,
            enable_security_rail=tiny_spec.enable_security_rail,
        )
        infra.tiny_agents[name] = agent
        return agent

    async def _dispose_tiny_agents(self) -> None:
        """Dispose every cached team-scoped tiny agent (best-effort, idempotent)."""
        infra = self.infra
        for agent in list(infra.tiny_agents.values()):
            try:
                await agent.aclose()
            except Exception:
                team_logger.debug(
                    "[{}] tiny agent dispose failed", self._member_name() or "?", exc_info=True
                )
        infra.tiny_agents.clear()

    @property
    def harness(self) -> Optional["MemberRuntime"]:
        """Return the member runtime driving this agent.

        Default is a ``TeamHarness`` over DeepAgent; an external CLI member
        carries an ``ExternalCliRuntime``. All round/runtime access goes
        through this :class:`MemberRuntime` surface — new code should not
        seek out the DeepAgent instance directly.
        """
        return self._configurator.harness

    @property
    def spec(self) -> Optional[TeamAgentSpec]:
        return self._configurator.spec

    @property
    def runtime_context(self) -> Optional[TeamRuntimeContext]:
        return self._configurator.ctx

    @property
    def coordination(self) -> CoordinationKernel:
        """Return the coordination kernel (event bus + dispatcher + lifecycle)."""
        return self._coordination

    @property
    def coordination_loop(self) -> Optional[EventBus]:
        """Return the underlying event bus.

        Kept as a public accessor for tests and legacy callers; new code
        should go through ``self.coordination`` instead.
        """
        return self._coordination.event_bus

    @property
    def role(self) -> TeamRole:
        return self._configurator.role

    @property
    def lifecycle(self) -> str:
        return self._configurator.lifecycle

    @property
    def team_spec(self) -> Optional[TeamSpec]:
        return self._configurator.team_spec

    @property
    def member_name(self) -> Optional[str]:
        return self._configurator.member_name

    @property
    def message_manager(self):
        return self._configurator.message_manager

    @property
    def task_manager(self):
        return self._configurator.task_manager

    @property
    def team_backend(self) -> Optional[TeamBackend]:
        return self._configurator.team_backend

    @property
    def session_id(self) -> Optional[str]:
        """Return the current session ID from the agent_teams contextvar.

        The contextvar is the single source of truth; reading from a cached
        state field would re-introduce double-bookkeeping bugs that the
        contextvar-only design was meant to eliminate.
        """
        from openjiuwen.agent_teams.context import get_session_id

        return get_session_id() or None

    @property
    def session_manager(self) -> SessionManager:
        """Return the session manager."""
        return self._session_manager

    @property
    def recovery_manager(self) -> RecoveryManager:
        """Return the recovery manager."""
        return self._recovery_manager

    @property
    def spawn_manager(self) -> SpawnManager:
        """Return the spawn manager."""
        return self._spawn_manager

    @property
    def stream_controller(self) -> StreamController:
        """Return the stream controller."""
        return self._stream_controller

    @property
    def round_budget_ledger(self) -> Any:
        """Return the leader's current round budget ledger (leader only)."""
        return self._coordination.round_budget_ledger

    def set_budget_ledger_getter(self, getter: Callable[[], Any]) -> None:
        """Wire the leader-ledger getter on an in-process teammate."""
        self._budget_ledger_getter = getter

    def is_round_budget_exhausted(self) -> bool:
        """Whether the shared team round budget is exhausted.

        Leader resolves its own ledger; in-process members resolve the
        leader's via the getter wired at spawn. A missing ledger
        (subprocess member / budget disabled) reports False so behavior
        stays unchanged.
        """
        getter = getattr(self, "_budget_ledger_getter", None)
        # Contract: the setter stores a sync zero-arg callable (the only
        # production writer is ``inprocess_spawn``'s lambda). Guard the
        # callability anyway so a bad wiring degrades to this agent's own
        # ledger instead of raising inside a poll handler.
        ledger = getter() if callable(getter) else self.round_budget_ledger
        return bool(ledger is not None and ledger.exhausted)

    def is_member_exhausted(self) -> bool:
        """Whether this member's current dispatch cycle is exhausted.

        Delegates to the coordination kernel's one-shot flag (reset on
        ``coordination.start``). Leader / unwired units report False so
        self-healing sweeps keep their old behavior.
        """
        probe = getattr(self._coordination, "is_member_exhausted", None)
        if not callable(probe):
            return False
        try:
            return probe() is True
        except Exception:  # noqa: BLE001 - probe must not break sweeps
            team_logger.warning(
                "member exhaustion probe failed",
                exc_info=True,
            )
            return False

    def has_pending_takeover_nudge(self) -> bool:
        """Whether an armed member-exhaustion takeover nudge is still pending.

        Leader-side probe for the stale-pending sweep: while the takeover
        timer is armed, deferring to it avoids waking the leader twice for
        the same repooled work. Unwired units report False.
        """
        probe = getattr(self._coordination, "has_pending_takeover_nudge", None)
        if not callable(probe):
            return False
        try:
            return probe() is True
        except Exception:  # noqa: BLE001 - probe must not break sweeps
            team_logger.warning(
                "takeover nudge probe failed",
                exc_info=True,
            )
            return False

    async def promote_member_exhausted_takeover(self) -> bool:
        """Inject an armed takeover nudge immediately (leader-side)."""
        probe = getattr(
            self._coordination, "promote_member_exhausted_takeover", None,
        )
        if not callable(probe):
            return False
        try:
            return await probe() is True
        except Exception:  # noqa: BLE001 - probe must not break sweeps
            team_logger.warning(
                "early takeover nudge failed",
                exc_info=True,
            )
            return False

    def set_exhaustion_notify(self, notify: Callable[[str], None]) -> None:
        """Wire the leader-kernel exhaustion notify on a teammate."""
        self._exhaustion_notify = notify

    def notify_member_exhausted(self, member_name: str) -> None:
        """Leader-side entry: register an exhausted member."""
        self._coordination.mark_member_exhausted(member_name)

    @property
    def event_listeners(self) -> list:
        """Return the registered event listeners."""
        return self._state.event_listeners

    @property
    def team_member(self) -> Optional[TeamMember]:
        """Return the TeamMember handle for this agent, if set."""
        return self._state.team_member

    async def is_shutdown_requested(self) -> bool:
        """Whether this teammate has been asked to shut down or already has.

        Leaders never carry a TeamMember handle (only teammates and human
        agents do), so this always returns False for leader agents.
        Includes ``SHUTDOWN`` itself because ``shutdown_self`` writes the
        terminal status directly before tearing down the stream — the
        finalize path must treat that as "already heading out" and not
        flip the status back to READY through a pause decision.
        Consumed by ``TeamRuntimeManager.finalize_member``.
        """
        member = self._state.team_member
        if member is None:
            return False
        status = await member.status()
        return status in (MemberStatus.SHUTDOWN_REQUESTED, MemberStatus.SHUTDOWN)

    @property
    def pending_user_query(self) -> str:
        """Return the pending user query string."""
        return self._state.pending_user_query

    @property
    def team_name(self) -> Optional[str]:
        """Return the team name from the runtime context."""
        return self._configurator.team_name

    async def update_status(self, status: MemberStatus) -> None:
        """Update the member status in the database."""
        await self._update_status(status)

    def persist_allocator_state(self) -> None:
        """Persist the model allocator state to the current session."""
        self._persist_allocator_state()

    # ------------------------------------------------------------------
    # Event listeners
    # ------------------------------------------------------------------

    def add_event_listener(self, handler) -> None:
        self._state.event_listeners.append(handler)

    def remove_event_listener(self, handler) -> None:
        try:
            self._state.event_listeners.remove(handler)
        except ValueError:
            pass

    async def lookup_human_agent_runtime(self, member_name: str) -> Optional["TeamAgent"]:
        """Resolve an inprocess-spawned human agent's live ``TeamAgent``.

        Used by ``HumanAgentInbox`` so the leader-side runtime can feed
        user input directly into the avatar's DeepAgent without going
        through the message bus. Returns ``None`` for subprocess
        spawns (cross-process delivery is out of scope for Phase 2)
        or when the avatar has not been spawned yet.
        """
        backend = self._configurator.team_backend
        if backend is None or not await backend.is_human_agent(member_name):
            return None
        return self._spawn_manager.lookup_inprocess_agent(member_name)

    def lookup_bridge_agent_runtime(self, member_name: str) -> Optional["TeamAgent"]:
        """Resolve an inprocess-spawned bridge agent's live ``TeamAgent``.

        Symmetric to ``lookup_human_agent_runtime``. The coordination
        message handler uses this when it needs to deliver a composed
        ``original_body + remote_reply`` payload directly into the
        bridge avatar's DeepAgent. Returns ``None`` for subprocess
        spawns or when the avatar has not been spawned yet.
        """
        backend = self._configurator.team_backend
        if backend is None or not backend.is_bridge_agent(member_name):
            return None
        return self._spawn_manager.lookup_inprocess_agent(member_name)

    def is_agent_ready(self) -> bool:
        return self._configurator.harness is not None

    def is_agent_running(self) -> bool:
        return self._is_agent_running()

    def idle_seconds(self) -> float | None:
        """Return seconds this member has been continuously idle, or None.

        Reads the process-local idle clock stamped by
        ``StreamController._map_state`` when the runtime settled into IDLE.
        ``None`` means the member is mid-round (BUSY) or has never settled,
        which is exactly what callers want: a busy member is by definition
        not stalled.
        """
        idle_since = self._state.idle_since
        if idle_since is None:
            return None
        return time.monotonic() - idle_since

    def last_round_started_ms(self) -> int | None:
        """Wall-ms start of this member's most recent round."""
        harness = self.harness
        return harness.last_round_started_ms if harness is not None else None

    def refresh_idle_baseline(self) -> None:
        """Re-base the idle clock so a pause window is not counted as idle.

        A member that was already idle when the team paused keeps its
        ``idle_since`` stamp while the monotonic clock advances across the
        whole pause — and, being idle, it has no paused round to resume, so
        it never re-enters IDLE to re-stamp itself. Without this re-base the
        first poll after resume would see a huge fabricated idle span. A busy
        member holds ``idle_since is None`` and is left alone; a cold start
        begins with ``None`` too, making this a no-op there.
        """
        if self._state.idle_since is not None:
            self._state.idle_since = time.monotonic()

    def has_in_flight_round(self) -> bool:
        return self._has_in_flight_round()

    async def deliver_input(self, content: Any, *, use_steer: bool = True) -> None:
        # The runtime's single supervisor serialises inputs: send() starts a
        # round when idle, steers (use_steer) or queues a follow-up when running.
        # No transition-window race, so no manual branch / pending queue here.
        harness = self.harness
        if harness is None:
            return
        await harness.send(content, immediate=use_steer)

    def set_background_task_controller(self, controller: Any) -> None:
        """Attach the embedder's background task controller to this member's brain.

        Forwarded to the runtime (TeamHarness), which keeps it across native
        rebuilds; the leader's SwarmflowTool reads it to register run handles for
        external pause/resume. No-op when no runtime is built yet.
        """
        harness = self.harness
        if harness is not None:
            harness.set_background_task_controller(controller)

    def has_pending_interrupt(self) -> bool:
        return self._stream_controller.has_pending_interrupt()

    async def start_agent(self, content: str) -> None:
        await self._start_agent(content)

    async def follow_up(self, content: str) -> None:
        harness = self.harness
        if harness is not None:
            await harness.send(content, immediate=False)

    async def cancel_agent(self) -> None:
        team_logger.debug("[{}] cancel_agent requested", self._member_name() or "?")
        await self._cancel_agent()

    async def destroy_team(self, force: bool = True) -> bool:
        # Snapshot session_id BEFORE coordination teardown. ``stop_coordination``
        # triggers ``SessionManager.release_session`` which resets the
        # contextvar; without the snapshot, ``_remove_self_from_pool`` would
        # be unable to identify which pool entry it owns and silently leak it.
        session_id_snapshot = self.session_id

        try:
            await self.cancel_agent()
        except Exception as e:
            team_logger.warning("[{}] cancel_agent during destroy failed: {}", self._member_name() or "?", e)

        try:
            await self._stop_coordination()
        except Exception as e:
            team_logger.warning("[{}] stop coordination during destroy failed: {}", self._member_name() or "?", e)

        # Drop any pool entry for this team so the next ``run_agent_team*``
        # call sees a clean slate. ``destroy_team`` is the leader-level
        # teardown sibling of ``TeamRuntimeManager.stop_team`` / ``delete_team``
        # — invoked directly on the TeamAgent it must still honor the
        # "stop_coordination implies pool.remove" invariant. Best-effort:
        # any failure is logged but does not break the destroy contract.
        await self._remove_self_from_pool(session_id_snapshot)

        if not self._configurator.team_backend:
            return False

        return await self._configurator.team_backend.force_clean_team(shutdown_members=force)

    async def _remove_self_from_pool(self, session_id: Optional[str]) -> None:
        """Best-effort detach from the process-global team runtime pool.

        Takes ``session_id`` as an explicit argument because the caller has
        to snapshot it before coordination teardown resets the contextvar.
        Reaches into ``GLOBAL_RUNNER`` to find the runtime manager rather
        than holding a back reference, because pool ownership is a
        runtime-layer concern that the TeamAgent must not couple to at
        construction time. Idempotent — a missing pool entry, a manager
        that was never lazily created, or any access failure all become
        no-ops with a warning log.
        """
        team_name = self._configurator.team_name
        if not team_name or not session_id:
            return
        try:
            from openjiuwen.core.runner.runner import GLOBAL_RUNNER

            manager = getattr(GLOBAL_RUNNER, "_team_runtime_manager", None)
            if manager is None:
                return
            pool = manager.pool
            entry = await pool.get(team_name)
            if entry is None or entry.current_session_id != session_id:
                return
            await pool.remove(team_name)
        except Exception as exc:
            team_logger.warning(
                "[{}] destroy_team pool cleanup failed: {}",
                self._member_name() or "?",
                exc,
            )

    async def steer(self, content: str) -> None:
        harness = self.harness
        if harness is not None:
            await harness.send(content, immediate=True)

    def is_valid_interrupt_resume(self, user_input) -> bool:
        """作答是否能消解当前挂起的中断（id 匹配门的对外暴露）。

        manager 准入门用它把「有中断挂起但作答 id 不匹配」（典型：用户
        作答上一张已失效卡片）挡在 success 之外；resume_interrupt 内部
        的同一校验保留作纵深防御。纯读谓词，可安全重复调用。
        """
        return self._stream_controller.is_valid_interrupt_resume(user_input)

    async def resume_interrupt(self, user_input) -> None:
        if not self._stream_controller.is_valid_interrupt_resume(user_input):
            team_logger.info("[{}] dropping stale interrupt resume input", self._member_name() or "?")
            return
        # The supervisor serialises the resume: send() either starts the resume
        # round (idle) or steers it into the active one — no pending queue.
        harness = self.harness
        if harness is not None:
            await harness.send(user_input)

    # ------------------------------------------------------------------
    # BaseAgent abstract method: configure
    # ------------------------------------------------------------------

    # pylint: disable=arguments-differ
    def configure(
            self,
            spec: TeamAgentSpec,
            context: TeamRuntimeContext,
            *,
            member_runtime: Optional["MemberRuntime"] = None,
    ) -> "TeamAgent":
        self._setup_infra(spec, context)
        self._setup_agent(spec, context, member_runtime=member_runtime)
        return self

    # ------------------------------------------------------------------
    # Team-specific configuration
    # ------------------------------------------------------------------

    def _setup_infra(self, spec: TeamAgentSpec, ctx: TeamRuntimeContext) -> None:
        self._configurator.setup_infra(
            spec,
            ctx,
            on_teammate_created=self._on_teammate_created,
            on_teammate_revive=self._revive_error_teammate,
            on_before_team_cleaned=self._finalize_team_worktrees_before_clean,
            on_team_cleaned=self._mark_team_cleaned,
            on_team_built=self._mark_team_built,
            on_team_build_failed=self._note_team_build_failed,
            on_team_build_recovered=self._clear_team_build_error,
        )

    def _setup_agent(
            self,
            spec: TeamAgentSpec,
            ctx: TeamRuntimeContext,
            *,
            member_runtime: Optional["MemberRuntime"] = None,
    ) -> None:
        # The leader-only async ``swarmflow`` tool is wired entirely inside the
        # NativeHarness async-tool framework (configurator builds the worker-model
        # resolver and gates the tool on it); TeamAgent no longer participates.
        self._configurator.setup_agent(
            spec,
            ctx,
            member_runtime=member_runtime,
        )

        # Build the member handle once for every role. ``create_member_handle``
        # is a pure constructor: it only needs the bound ``team_backend``
        # (``setup_infra`` wires that up for all roles before this runs) and
        # never touches the database. The leader's own DB row may not exist
        # yet at this point -- it only materializes when the leader calls
        # ``BuildTeamTool`` mid-round -- but ``TeamMember`` tolerates a missing
        # row, so the handle is created eagerly here just like teammates. This
        # keeps status / execution transitions flowing to the DB for every
        # role, including the leader and cold-recovered agents.
        if ctx.member_name:
            self._state.team_member = create_member_handle(
                member_name=ctx.member_name,
                blueprint=self._configurator.blueprint,
                infra=self._configurator.infra,
                agent_card=self.card,
            )

        self._coordination.setup(role=ctx.role)
        self._register_team_completion_callbacks()
        self._register_reliability_local_sink()

    def _register_team_completion_callbacks(self) -> None:
        """Wire optional team-completion callbacks into the coordination layer.

        Runs once, after the DeepAgent is fully built (rails mounted) and the
        dispatcher exists. Extracts
        any ``TeamSkillRail`` mounted on the agent and registers its
        ``notify_team_completed`` hook with the ``TeamCompletionHandler``
        so a drained task board triggers skill evolution — no per-event
        rail lookup. No-op when the harness, dispatcher, or rail is absent.
        """
        harness = self._configurator.harness
        dispatcher = self._coordination.dispatcher
        if harness is None or dispatcher is None:
            return
        from openjiuwen.harness.rails import TeamSkillCreateRail, TeamSkillEvolutionRail

        for rail_type in (TeamSkillEvolutionRail, TeamSkillCreateRail):
            for rail in harness.find_rails(rail_type):
                notify_team_completed = getattr(rail, "notify_team_completed", None)
                if notify_team_completed is not None:
                    dispatcher.team_completion.register_completion_callback(notify_team_completed)

    def _register_reliability_local_sink(self) -> None:
        """Wire the leader's reliability rail to its in-process anomaly sink.

        Leader self-monitoring routes the leader's own anomalies straight to
        the ReliabilityHandler instead of publishing an event the leader's
        messager self-filter would drop. Runs after the dispatcher is built,
        mirroring ``_register_team_completion_callbacks``. No-op when the
        harness, dispatcher, or reliability handler is absent (reliability
        disabled, or a non-leader member whose rail has no local reporter).
        """
        harness = self._configurator.harness
        dispatcher = self._coordination.dispatcher
        if harness is None or dispatcher is None:
            return
        handler = getattr(dispatcher, "reliability", None)
        if handler is None:
            return
        from openjiuwen.agent_teams.reliability.rail import ReliabilityRail

        for rail in harness.find_rails(ReliabilityRail):
            rail.bind_local_sink(handler.handle_local_anomaly)

    def _resolve_agent_spec(
            self,
            spec: TeamAgentSpec,
            role: TeamRole,
            member_name: Optional[str] = None,
    ):
        return self._configurator.resolve_agent_spec(spec, role, member_name)

    def update_model_pool(self, new_pool: "list[ModelPoolEntry]") -> None:
        self._configurator.update_model_pool(new_pool)
        if self._configurator.spec is None or self.role != TeamRole.LEADER:
            return
        team_session = self._session_manager.team_session
        if team_session is None:
            return
        self._recovery_manager.persist_leader_config(team_session)

    def attach_model_allocator(
            self,
            allocator: "ModelAllocator",
            *,
            leader_allocation: Optional["Allocation"] = None,
    ) -> None:
        self._configurator.attach_model_allocator(allocator, leader_allocation=leader_allocation)

    def restore_allocator_state(self, state: dict) -> None:
        self._configurator.restore_allocator_state(state)

    def _create_workspace_manager(
            self,
            spec: TeamAgentSpec,
            ctx: TeamRuntimeContext,
    ) -> "TeamWorkspaceManager":
        return self._configurator.create_workspace_manager(spec, ctx)

    def _create_worktree_manager(self, spec: TeamAgentSpec) -> "WorktreeManager":
        return self._configurator.create_worktree_manager(spec)

    # ------------------------------------------------------------------
    # BaseAgent abstract methods: invoke / stream
    # ------------------------------------------------------------------

    async def invoke(self, inputs, session=None):
        team_logger.info("[{}] invoke start, role={}", self._member_name() or "?", self.role.value)
        self._stream_controller.stream_queue = asyncio.Queue()
        # Cache the user query so CoordinationManager can pass it to the
        # memory pipeline during start(). ``.get`` default does not cover a
        # present-but-None value, so normalize an empty/None query to "".
        raw_query = (inputs.get("query") or "") if isinstance(inputs, dict) else str(inputs)
        self._state.pending_user_query = raw_query
        routed_payloads = self._initial_leader_route_payloads(raw_query)
        _open_budget = getattr(self._coordination, "open_round_budget", None)
        if _open_budget is not None:
            _open_budget(new_round=bool(raw_query), session=session)
        await self._coordination.start(session)
        try:
            if routed_payloads is not None:
                await self._dispatch_initial_leader_route(routed_payloads)
            else:
                # Only drive a first round when there is an actual message.
                # Spawn / recover / resume with no input must not fabricate a
                # round; the mailbox poll below delivers only real pending
                # messages (no-op when the inbox is empty).
                if raw_query:
                    await self._coordination.enqueue_user_input(inputs)
                await self._coordination.enqueue_initial_mailbox_poll()
                await self._coordination.enqueue_initial_task_poll()
            last_result = None
            while True:
                chunk = await self._stream_controller.stream_queue.get()
                if chunk is None:
                    break
                last_result = chunk
            return last_result
        finally:
            await self._coordination.finalize_round()

    async def broadcast(self, content: str) -> "DeliverResult":
        """Broadcast a user-side announcement; returns the delivery result."""
        from openjiuwen.agent_teams.interaction import UserInbox

        if self._configurator.team_backend is None:
            raise RuntimeError("TeamAgent.broadcast requires a configured team backend")
        return await UserInbox(self._configurator.team_backend.message_manager).broadcast(content)

    async def human_agent_say(
            self,
            content: str,
            to: Optional[str] = None,
            *,
            sender: Optional[str] = None,
    ) -> "DeliverResult":
        """Speak as a registered human-agent member; returns the delivery result."""
        from openjiuwen.agent_teams.interaction import HumanAgentInbox

        if self._configurator.team_backend is None:
            raise RuntimeError("TeamAgent.human_agent_say requires a configured team backend")
        return await HumanAgentInbox(
            self._configurator.team_backend,
            self._configurator.team_backend.message_manager,
        ).send(content, to=to, sender=sender)

    async def stream(self, inputs, session=None, stream_modes=None):
        team_logger.info("[TeamAgent] [{}] stream start, role={}", self._member_name() or "?", self.role.value)
        self._stream_controller.stream_queue = asyncio.Queue()
        # ``.get`` default does not cover a present-but-None value, so
        # normalize an empty/None query to "".
        raw_query = (inputs.get("query") or "") if isinstance(inputs, dict) else str(inputs)
        self._state.pending_user_query = raw_query
        routed_payloads = self._initial_leader_route_payloads(raw_query)
        # Round budget ledger boundary: a user query opens a
        # new round (follow-ups and post-pause follow-ups alike); an empty
        # query is a spawn/recover/resume cycle and keeps the ledger.
        # 能力探测守卫：测试替身/外部子类化的 coordination 可能未实现
        # open_round_budget——预算治理不得阻断主链路
        _open_budget = getattr(self._coordination, "open_round_budget", None)
        if _open_budget is not None:
            _open_budget(new_round=bool(raw_query), session=session)

        await self._coordination.start(session)
        try:
            if routed_payloads is not None:
                await self._dispatch_initial_leader_route(routed_payloads)
            else:
                # Only drive a first round when there is an actual message.
                # Spawn / recover / resume with no input must not fabricate a
                # round; the mailbox poll below delivers only real pending
                # messages (no-op when the inbox is empty).
                if raw_query:
                    await self._coordination.enqueue_user_input(inputs)
                await self._coordination.enqueue_initial_mailbox_poll()
                await self._coordination.enqueue_initial_task_poll()
            while True:
                chunk = await self._stream_controller.stream_queue.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            await self._coordination.finalize_round()

    async def interact(self, message: str) -> None:
        await self._coordination.enqueue_user_input(message)

    # ------------------------------------------------------------------
    # Coordination lifecycle (delegates to CoordinationManager; kept as
    # public wrappers because tests drive them by name)
    # ------------------------------------------------------------------

    async def _start_coordination(self, session=None) -> None:
        await self._coordination.start(session)

    async def _pause_coordination(self) -> None:
        await self._coordination.pause()

    async def pause_coordination(self) -> None:
        """Pause coordination without tearing down teammate processes."""
        await self._pause_coordination()

    async def _stop_coordination(
            self,
            *,
            on_quiesced: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        await self._coordination.stop(on_quiesced=on_quiesced)

    async def stop_coordination(
            self,
            *,
            on_quiesced: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Stop coordination and shut down all spawned teammates.

        ``on_quiesced`` is forwarded to the coordination kernel and runs
        before the kernel and tiny-agent resources are torn down.

        The tiny-agent sweep runs in ``finally``: the kernel's teardown tail
        re-raises ``CancelledError`` after it finished reclaiming (deferred
        cancellation), and the sweep must not be skipped on that path.
        """
        try:
            await self._stop_coordination(on_quiesced=on_quiesced)
        finally:
            await self._dispose_tiny_agents()

    async def dispose_coordination(self) -> None:
        """Tear down coordination resources after this member's task ends.

        Counterpart of :meth:`stop_coordination` for spawned members: their
        asyncio task can be cancelled by the leader's teardown long before any
        pause/stop lifecycle transition, and the event bus (run loop + poll
        timers) would otherwise keep running. Skips the pause/stop
        memory/status semantics — see ``CoordinationKernel.dispose``.

        The member's cached tiny agents are team-scoped resources that do
        not outlive this task either, so they are closed like the
        ``stop_coordination`` path does (best-effort, idempotent).

        The tiny-agent sweep runs in ``finally``: the kernel re-raises
        ``CancelledError`` once its deferred teardown finished, and the
        owning task being cancelled must not skip the sweep.
        """
        try:
            await self._coordination.dispose()
        finally:
            await self._dispose_tiny_agents()

    def _close_stream(self) -> None:
        self._coordination.close_stream()

    @property
    def _subscribed_topics(self) -> list[str]:
        return self._coordination.subscribed_topics

    def _is_agent_running(self) -> bool:
        return self._stream_controller.is_agent_running()

    def _has_in_flight_round(self) -> bool:
        return self._stream_controller.has_in_flight_round()

    async def _cancel_agent(self) -> None:
        await self._stream_controller.cancel_agent()

    async def shutdown_self(self) -> None:
        member_name = self._member_name() or "?"
        team_logger.info("[{}] shutdown_self requested", member_name)
        await self._stream_controller.cooperative_cancel()
        if self._state.team_member is not None:
            try:
                await self._state.team_member.update_status(MemberStatus.SHUTDOWN)
            except Exception as e:
                team_logger.debug(
                    "[{}] post-clean status update failed (expected): {}",
                    member_name,
                    e,
                )
        await self._dispose_tiny_agents()
        self._close_stream()

    async def finalize_non_contributing_worktrees(self) -> None:
        """Finalize current-session worktrees that did not contribute commits."""
        if self.role != TeamRole.LEADER:
            return
        await self._spawn_manager.worktree_lifecycle.finalize_non_contributing_member_worktrees()

    async def _finalize_team_worktrees_before_clean(self) -> None:
        """Finalize current-session teammate worktrees before team DB deletion."""
        if self.role != TeamRole.LEADER:
            return
        await self._spawn_manager.worktree_lifecycle.finalize_all_member_worktrees_for_team_clean()

    async def conclude_completed_round(self, member_count: int, task_count: int) -> None:
        """Emit a team-completed marker chunk, then close the leader stream.

        Drives the auto-pause path for a completed persistent team: closing
        the stream makes the Runner's stream loop break on the None sentinel
        and call ``manager.finalize``, which pauses the team. The marker
        chunk lets the SDK consumer distinguish a completion-driven end from
        an error/cancel end. Best-effort and idempotent -- the completion
        handler's rising-edge guard ensures one call per completion.
        """
        team_logger.info(
            "[{}] concluding completed round: {} member(s), {} task(s)",
            self._member_name() or "?",
            member_count,
            task_count,
        )
        self._stream_controller.emit_completion_and_close(member_count, task_count)

    async def _start_agent(self, initial_message: Any) -> None:
        harness = self.harness
        if harness is not None:
            await harness.send(initial_message)

    def _initial_leader_route_payloads(self, raw_query: str) -> list["InteractPayload"] | None:
        """Parse leader initial input when it uses explicit team routing."""
        if not raw_query or self.role != TeamRole.LEADER or self.team_backend is None:
            return None

        from openjiuwen.agent_teams.interaction.router import parse_interact_str

        parsed = parse_interact_str(raw_query)
        if parsed and any(not isinstance(payload, GodViewMessage) for payload in parsed):
            return parsed
        return None

    async def _dispatch_initial_leader_route(self, payloads: list["InteractPayload"]) -> None:
        """Dispatch a leader-run initial routed input without starting leader LLM."""
        from openjiuwen.agent_teams.runtime.manager import TeamRuntimeManager

        result = await TeamRuntimeManager.dispatch_payloads(self, payloads)
        if result.ok:
            return

        await self._emit_interact_failed(result.reason)
        self._stream_controller.close_stream()

    async def _emit_interact_failed(self, reason: Optional[str]) -> None:
        """Emit a stream-visible failure for initial interact routing."""
        if self._stream_controller.stream_queue is None:
            return
        from openjiuwen.agent_teams.schema.stream import TeamOutputSchema

        await self._stream_controller.stream_queue.put(
            TeamOutputSchema(
                type="message",
                index=0,
                payload={
                    "event_type": "team.interact.failed",
                    "reason": reason,
                },
                source_member=self._member_name(),
                role=self.role,
            )
        )

    async def _update_status(self, status: MemberStatus) -> None:
        if self._state.team_member:
            await self._state.team_member.update_status(status)

    async def _update_execution(self, status: ExecutionStatus) -> None:
        if self._state.team_member:
            await self._state.team_member.update_execution_status(status)

    async def _wake_mailbox_if_interrupt_cleared(self) -> None:
        await self._coordination.wake_mailbox_if_interrupt_cleared()

    async def _request_completion_poll(self) -> None:
        """Enqueue a POLL_TASK so the leader re-evaluates team completion now.

        Leader + persistent only: temporary teams conclude via clean_team,
        and teammates never own the team-level conclusion. Lets a round-end
        settle trigger the completion check immediately instead of waiting
        for the next periodic POLL_TASK tick. Best-effort -- an absent or
        stopped event bus silently drops the enqueue.
        """
        if self.role != TeamRole.LEADER or self.lifecycle != "persistent":
            return
        from openjiuwen.agent_teams.agent.coordination.event_bus import (
            InnerEventMessage,
            InnerEventType,
        )

        await self._coordination.enqueue(
            InnerEventMessage(event_type=InnerEventType.POLL_TASK),
        )

    def _member_name(self) -> Optional[str]:
        return self._configurator.member_name

    def _team_name(self) -> Optional[str]:
        return self._configurator.team_name

    # ------------------------------------------------------------------
    # Rail / callback proxies to internal DeepAgent
    # ------------------------------------------------------------------

    async def register_rail(self, rail: AgentRail) -> "TeamAgent":
        harness = self._configurator.harness
        if harness is not None:
            await harness.register_rail(rail)
        return self

    async def unregister_rail(self, rail: AgentRail) -> "TeamAgent":
        harness = self._configurator.harness
        if harness is not None:
            await harness.unregister_rail(rail)
        return self

    # ------------------------------------------------------------------
    # Spawn / clone helpers
    # ------------------------------------------------------------------

    def build_spawn_payload(
            self,
            ctx: TeamRuntimeContext,
            *,
            initial_message: Optional[str] = None,
    ) -> dict[str, Any]:
        return self._configurator.build_spawn_payload(ctx, initial_message=initial_message)

    def build_member_context(self, member_spec: TeamMemberSpec) -> TeamRuntimeContext:
        return self._configurator.build_member_context(member_spec)

    def build_spawn_config(self, ctx: TeamRuntimeContext) -> SpawnAgentConfig:
        return self._configurator.build_spawn_config(ctx)

    @classmethod
    async def from_spawn_payload(cls, payload: Dict[str, Any]) -> "TeamAgent":
        from openjiuwen.core.single_agent.schema.agent_card import AgentCard

        spec = TeamAgentSpec.model_validate(payload["spec"])
        context = TeamRuntimeContext.model_validate(payload["context"])

        # Rebuild the provider-based build context from its serializable seed:
        # ``build_context`` is excluded from JSON and is None after validation,
        # so without this a spawned member loses every provider-assembled
        # capability. No-op for the legacy path (no seed).
        spec.materialize_build_context()

        agent_spec = spec.agents.get(context.role.value) or spec.agents["leader"]
        team_name = (context.team_spec.team_name if context.team_spec else None) or spec.team_name
        card_id = f"{team_name}_{context.member_name}" if context.member_name else "unknown"
        card = agent_spec.card or AgentCard(
            id=card_id,
            name=context.member_name or "unknown",
            description=f"Teammate: {context.desc}" if context.desc else "Teammate",
        )
        agent = cls(card)
        agent.configure(spec, context)
        return agent

    async def _on_teammate_created(self, teammate_id: str):
        team_logger.info("[{}] on_teammate_created: {}", self._member_name() or "?", teammate_id)
        ctx = await self._spawn_manager.build_context_from_db(teammate_id)
        if ctx is None:
            return
        # No first-start message: a member's DB ``prompt`` is its private
        # system-prompt addendum (carried on ``ctx.member_prompt``), not a
        # startup instruction. Members come up subscribed-only and receive
        # real work from the leader via send_message / task assignment.
        await self.spawn_teammate(
            ctx,
            initial_message=None,
            session=self.session_id,
            spawn_config=SpawnConfig(health_check_timeout=30, health_check_interval=50),
        )

    async def _revive_error_teammate(self, member_name: str) -> None:
        """发配按需拉起（spawn-on-dispatch）：ERROR（进程级失败）成员被发消息时
        后台重启。CAS ERROR→RESTARTING 抢重启所有权，与 recover_team / 健康检查
        路径互斥；失败说明已有重启在进行，直接放弃。邮箱行已持久化，成员复活后
        的 initial mailbox/task sweep 会消费积压。"""
        if self.role != TeamRole.LEADER:
            return
        team_backend = self._configurator.team_backend
        if team_backend is None:
            return
        try:
            won = await team_backend.db.member.try_transition_member_status(
                member_name,
                team_backend.team_name,
                MemberStatus.ERROR,
                MemberStatus.RESTARTING,
            )
        except Exception as e:
            team_logger.warning(
                "[{}] revive-dispatch status CAS failed for {}: {}",
                self._member_name() or "?",
                member_name,
                e,
            )
            return
        if not won:
            return
        await self._spawn_manager.restart_teammate(member_name)

    async def _mark_team_cleaned(self) -> None:
        """Latch ``state.team_cleaned`` from the ``clean_team`` success path.

        Wired into ``TeamBackend`` via
        ``setup_team_backend(on_team_cleaned=...)``. ``clean_team`` runs
        synchronously inside the leader's DeepAgent round, so setting the
        flag here guarantees it is visible before
        ``StreamController._on_idle_settled`` evaluates terminal
        conditions — no reliance on the racy ``TeamCleanedEvent``
        bus handler, which the leader deliberately ignores (see
        ``coordination/handlers/agent_lifecycle.py::on_cleaned``).
        """
        team_logger.info("[{}] clean_team completed; latching team_cleaned", self._member_name() or "?")
        from openjiuwen.agent_teams.runtime.metadata import TEAM_DB_STATE_CLEANED

        await self._persist_team_db_state(TEAM_DB_STATE_CLEANED)
        self._state.team_cleaned = True

    async def _mark_team_built(self) -> None:
        """Persist that the team DB row has been created."""
        team_logger.info("[{}] build_team completed; latching team DB state", self._member_name() or "?")
        from openjiuwen.agent_teams.runtime.metadata import TEAM_DB_STATE_CREATED

        self._state.team_cleaned = False
        # A successful (re)build supersedes any earlier failure latch.
        self._state.team_build_error = None
        await self._persist_team_db_state(TEAM_DB_STATE_CREATED)
        # F_62: build_team may have chosen scheduled dispatch — arm the
        # scheduler now, before any teammate spawn or task creation.
        await self._coordination.notify_team_built()

    async def _note_team_build_failed(self, error: str) -> None:
        """Latch a build_team failure for the round-end settle path.

        Wired into ``TeamBackend`` via
        ``setup_team_backend(on_team_build_failed=...)`` and fired by the
        build_team tool wrapper before the exception is re-raised into the
        tool boundary. ``StreamController._on_idle_settled`` reads (and
        clears) the latch at round-chain end to emit a terminal task_failed
        chunk, so a failed build cannot pass as a clean round.
        """
        team_logger.error(
            "[{}] build_team failed; latching for round-end report: {}",
            self._member_name() or "?",
            error,
        )
        self._state.team_build_error = error

    async def _clear_team_build_error(self) -> None:
        """Clear a stale build-error latch on the half-built path.

        Wired via ``setup_team_backend(on_team_build_recovered=...)``: a
        failed build attempt whose team row already exists means the team
        is usable — any earlier never-built latch would emit a degraded
        alert contradicting the "team exists, continue" guidance.
        """
        if self._state.team_build_error is not None:
            team_logger.info(
                "[{}] build_team half-built recovery; clearing stale build-error latch",
                self._member_name() or "?",
            )
            self._state.team_build_error = None

    async def _persist_team_db_state(self, db_state: str) -> None:
        """Persist the team DB lifecycle state into the active checkpoint."""
        team_session = self._session_manager.team_session
        team_name = self._configurator.team_name
        if team_session is None or team_name is None:
            return
        from openjiuwen.agent_teams.runtime.metadata import merge_team_db_state

        merge_team_db_state(team_session, team_name, db_state)
        await team_session.flush_checkpoint()

    async def spawn_teammate(
            self,
            ctx: TeamRuntimeContext,
            *,
            initial_message: Optional[str] = None,
            session: Optional[Any] = None,
            spawn_config: Optional[SpawnConfig] = None,
    ):
        return await self._spawn_manager.spawn_teammate(
            ctx,
            initial_message=initial_message,
            session=session,
            spawn_config=spawn_config,
        )

    async def auto_start_member(self, member_name: str) -> bool:
        """Start a single UNSTARTED member via TeamBackend.startup_member.

        Best-effort: failure is logged but does not raise.
        Returns True if the member was started.
        """
        backend = self.team_backend
        if backend is None or not backend.is_leader:
            return False
        try:
            started = await backend.startup_member(member_name, on_created=self._on_teammate_created)
        except Exception as exc:
            team_logger.exception("auto_start_member({}) failed: {}", member_name, exc)
            return False
        if started:
            team_logger.info("Auto-started member via interact: {}", member_name)
        return started

    async def auto_start_all(self) -> list[str]:
        """Start all UNSTARTED members via TeamBackend.startup.

        Best-effort: failure is logged but does not raise.
        Returns list of member names that were started.
        """
        backend = self.team_backend
        if backend is None or not backend.is_leader:
            return []
        try:
            started = await backend.startup(on_created=self._on_teammate_created)
            if started:
                team_logger.info("Auto-started members via interact broadcast: {}", started)
            return started
        except Exception as exc:
            team_logger.error("auto_start_all failed: {}", exc)
            return []

    # ------------------------------------------------------------------
    # Fault tolerance: cleanup, restart, recover
    # ------------------------------------------------------------------

    async def resume_for_new_session(self, session) -> None:
        await self._session_manager.resume_for_new_session(session)

    async def recover_for_existing_session(self, session) -> None:
        """Recover an existing session checkpoint on a running TeamAgent.

        Unlike recover_from_session which constructs a fresh agent, this
        method reuses the current agent and assumes session.pre_run() has
        already restored checkpoint state. Used for session switches that
        should not unwind the entire team.
        """
        await self._stop_coordination()
        await self._session_manager.recover_for_existing_session(session)

    async def recover_team(self) -> list[str]:
        return await self._recovery_manager.recover_team()

    # ------------------------------------------------------------------
    # Leader config persistence / recovery
    # ------------------------------------------------------------------

    def _persist_leader_config(self, session) -> None:
        self._recovery_manager.persist_leader_config(session)

    def persist_session_manifest(self, session) -> None:
        """Persist the minimum session manifest needed for recovery and cleanup."""
        self._recovery_manager.persist_leader_config(session)

    def _persist_allocator_state(self) -> None:
        self._recovery_manager.persist_allocator_state(self._session_manager.team_session)

    @classmethod
    def recover_from_session(
            cls,
            session,
            team_name: str,
            runtime_spec: TeamAgentSpec | None = None,
    ) -> "TeamAgent":
        """Reconstruct a leader TeamAgent from a session checkpoint.

        Args:
            session: Prepared agent team session whose checkpoint was already
                restored via ``pre_run``.
            team_name: Identifies which team's bucket to load. A session can
                hold state for multiple teams; the caller must specify which.
            runtime_spec: Optional live spec from the current process. Used to
                reinject ``build_context`` and ``memory.embedding_config``, which
                are ``Field(exclude=True)`` and never survive the checkpoint
                round-trip. When omitted the recovered spec is used as-is
                (rebuilding context from its seed).

        Raises:
            ValueError: When the session has no bucket for ``team_name`` or
                the bucket is missing the leader spec.
        """
        from openjiuwen.agent_teams.runtime.metadata import read_team_namespace
        from openjiuwen.core.single_agent.schema.agent_card import AgentCard

        bucket = read_team_namespace(session, team_name)
        if bucket is None:
            raise ValueError(f"No persisted state for team '{team_name}' in session")
        spec_data = bucket.get("spec")
        if spec_data is None:
            raise ValueError(f"No leader spec found for team '{team_name}'")
        spec = TeamAgentSpec.model_validate(spec_data)
        cls._prune_retired_spec_elements(spec, team_name)
        # build_context is Field(exclude=True) and dropped on the checkpoint
        # round-trip. Prefer the live runtime spec's context on warm recovery;
        # otherwise rebuild it from the serializable seed so provider-based
        # members survive a cold restart. No-op for legacy.
        if runtime_spec is not None and runtime_spec.build_context is not None:
            spec.build_context = runtime_spec.build_context
        # embedding_config is also Field(exclude=True) — reinject from the
        # live spec so resolve_embedding_config can find it during configure.
        if runtime_spec is not None and runtime_spec.memory and runtime_spec.memory.embedding_config:
            if spec.memory:
                spec.memory.embedding_config = runtime_spec.memory.embedding_config
        cls._refresh_model_choices_from_runtime(spec, runtime_spec)
        spec.materialize_build_context()
        context = TeamRuntimeContext.model_validate(bucket["context"])

        agent_spec = spec.agents.get(context.role.value) or spec.agents["leader"]
        card_id = f"{team_name}_{context.member_name}" if context.member_name else "leader"
        card = agent_spec.card or AgentCard(
            id=card_id,
            name=context.member_name or "leader",
        )
        agent = cls(card)
        agent.configure(spec, context)
        allocator_state = bucket.get("model_allocator_state")
        if allocator_state:
            agent.restore_allocator_state(allocator_state)
        # Inject session_id into the agent_teams contextvar so the immediately
        # following ``recover_team`` flow (and its restart_teammate -> spawn
        # chain) can read it via ``get_session_id``. We deliberately do NOT
        # take a Token here: this is a classmethod and the bind / release
        # contract is owned by ``SessionManager``; the caller's context is
        # short-lived (manager._apply_action) and the pool entry that holds
        # the leader will eventually go through bind_session for proper
        # Token-managed lifecycle.
        from openjiuwen.agent_teams.context import set_session_id

        set_session_id(session.get_session_id())
        return agent

    @classmethod
    def _prune_retired_spec_elements(cls, spec: TeamAgentSpec, team_name: str) -> None:
        """Drop tool/rail provider types the current build has retired.

        Recovery hygiene: the checkpoint may name element types that no
        longer exist (e.g. a removed swarm.* tool). Fresh construction stays
        fail-fast; here a retired type degrades to "absent" so one stale
        entry cannot kill the whole team rebuild.
        """
        from openjiuwen.harness.schema.deep_agent_spec import drop_unregistered_elements

        for role, member_spec in spec.agents.items():
            dropped = drop_unregistered_elements(member_spec)
            if dropped["tools"] or dropped["rails"]:
                team_logger.warning(
                    "recover_from_session: dropped retired element types from persisted spec "
                    "(team={}, role={}, tools={}, rails={})",
                    team_name, role, dropped["tools"], dropped["rails"],
                )

    @classmethod
    def _refresh_model_choices_from_runtime(
            cls,
            spec: TeamAgentSpec,
            runtime_spec: TeamAgentSpec | None,
    ) -> None:
        """Re-point model choices at the CURRENT config, not the checkpoint.

        The persisted spec froze model names/endpoints at team-creation
        time, and riding a stale model name would send the recovered team to
        a dead or unintended endpoint. Per-member models copy by role key
        (only when the live spec actually declares one); team-level
        pool/router fields copy wholesale. The allocator state restored
        during recovery is just rotation counters guarded by a pool digest,
        so a changed pool resets the rotation instead of reviving stale
        names.
        """
        if runtime_spec is None:
            return
        if runtime_spec.model_pool:
            spec.model_pool = runtime_spec.model_pool
            spec.model_pool_strategy = runtime_spec.model_pool_strategy
        if runtime_spec.model_router is not None:
            spec.model_router = runtime_spec.model_router
        if runtime_spec.model_intelli_router is not None:
            spec.model_intelli_router = runtime_spec.model_intelli_router
        for role, member_spec in spec.agents.items():
            fresh = runtime_spec.agents.get(role)
            if fresh is not None and fresh.model is not None:
                member_spec.model = fresh.model


__all__ = ["TeamAgent"]
