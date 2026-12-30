# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unified TeamAgent implementation."""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    Optional,
)

from openjiuwen.agent_teams.agent.agent_configurator import AgentConfigurator
from openjiuwen.agent_teams.agent.coordination import (
    CoordinationKernel,
    EventBus,
)
from openjiuwen.agent_teams.agent.member import TeamMember
from openjiuwen.agent_teams.agent.member_activity import (
    IdleSignal,
    MemberActivityRegistry,
    parse_member_status,
)
from openjiuwen.agent_teams.agent.goal_coordinator import TeamGoalCoordinator
from openjiuwen.agent_teams.agent.member_factory import create_member_handle
from openjiuwen.agent_teams.agent.recovery_manager import RecoveryManager
from openjiuwen.agent_teams.agent.session_manager import SessionManager
from openjiuwen.agent_teams.agent.spawn_manager import SpawnManager
from openjiuwen.agent_teams.agent.state import TeamAgentState
from openjiuwen.agent_teams.agent.stream_controller import StreamController
from openjiuwen.agent_teams.fork import ForkContext
from openjiuwen.agent_teams.harness import TeamHarness
from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.interaction.payload import DeliverResult, GodViewMessage
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.status import (
    ExecutionStatus,
    MemberStatus,
    retire_target,
)
from openjiuwen.agent_teams.schema.stream import is_team_event_marker
from openjiuwen.agent_teams.schema.team import (
    TeamMemberSpec,
    TeamRole,
    TeamRuntimeContext,
    TeamSpec,
)
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, raise_error
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.common.run_context import RunContext
from openjiuwen.core.runner.spawn.agent_config import SpawnAgentConfig
from openjiuwen.core.runner.spawn.process_manager import SpawnConfig
from openjiuwen.core.single_agent.base import BaseAgent
from openjiuwen.core.single_agent.rail.base import AgentRail
from openjiuwen.harness.execution_subject import (
    ExecutionSubject,
    execution_subject_scope,
)
from openjiuwen.harness.schema.deep_agent_spec import supports_member_preparation

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.member_runtime import MemberRuntime
    from openjiuwen.agent_teams.interaction.payload import InteractPayload
    from openjiuwen.agent_teams.models.allocator import Allocation, ModelAllocator
    from openjiuwen.agent_teams.models.pool import ModelPoolEntry
    from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager
    from openjiuwen.agent_teams.tiny_agent import TinyAgent
    from openjiuwen.agent_teams.tools.member_options import MemberBuiltinModel
    from openjiuwen.agent_teams.workflow.swarmflow_infra import SwarmflowInfra
    from openjiuwen.harness.execution_subject import ExecutionSubject
    from openjiuwen.harness.tools.worktree import WorktreeManager


def team_member_execution_subject(
    *,
    session_id: str,
    team_name: str,
    member_name: str,
    display_name: str,
    is_leader: bool = False,
) -> ExecutionSubject:
    """Build the trajectory owner identity of one Team member execution.

    Shared by every execution acting under a member name (long-lived members,
    swarmflow workers and avatars), so they land in the same trajectory lane.
    One-shot reviewers use :func:`team_reviewer_execution_subject` instead.

    Args:
        session_id: Session the Team runs in.
        team_name: Team the member belongs to.
        member_name: Member name, unique within the team.
        display_name: Name shown on the trajectory lane.
        is_leader: Whether the member is the team leader.

    Returns:
        The execution subject to bind around the member's spans.
    """
    return ExecutionSubject(
        subject_id=f"team-member:{session_id}:{team_name}:{member_name}",
        display_name=display_name,
        kind="team_leader" if is_leader else "team_member",
        parent_subject_id="",
        session_id=session_id,
    )


def team_reviewer_execution_subject(
    *,
    session_id: str,
    team_name: str,
    task_id: str,
    reviewer: str,
    review_round: int,
    attempt: int = 0,
    assignee: str | None = None,
) -> ExecutionSubject:
    """Build the trajectory owner identity of one temp reviewer harness run.

    A scheduled-dispatch reviewer is a one-shot harness built per review round
    (and rebuilt per retry attempt) with a fresh context, so each run is its
    own execution and gets its own subject. Keying on the reviewer name alone
    is wrong twice over: ``reviewer_id`` is numbered per task (every task's
    first verifier is ``verifier_1``), so concurrent reviews of different tasks
    would interleave in one lane, and successive rounds would be recorded as
    one conversation whose context was swapped out mid-way.

    The kind stays ``team_member`` so the run shows as a team lane; the parent
    points at the assignee whose deliverable is under review.

    Args:
        session_id: Session the Team runs in.
        team_name: Team the reviewed task belongs to.
        task_id: Task under review.
        reviewer: Reviewer id stored on the task (e.g. ``challenger_1``).
        review_round: Review round this run votes in.
        attempt: Zero-based retry attempt within the round.
        assignee: Member whose deliverable is reviewed, if any.

    Returns:
        The execution subject to bind around the reviewer harness run.
    """
    subject_id = f"team-reviewer:{session_id}:{team_name}:{task_id}:{reviewer}:r{review_round}"
    display_name = f"{reviewer} · {task_id} · R{review_round}"
    if attempt:
        subject_id = f"{subject_id}:a{attempt}"
        display_name = f"{display_name} · retry {attempt}"
    parent_subject_id = ""
    if assignee:
        parent_subject_id = team_member_execution_subject(
            session_id=session_id,
            team_name=team_name,
            member_name=assignee,
            display_name=assignee,
        ).subject_id
    return ExecutionSubject(
        subject_id=subject_id,
        display_name=display_name,
        kind="team_member",
        parent_subject_id=parent_subject_id,
        session_id=session_id,
    )


# pylint: disable=too-many-public-methods


def _interrupt_runtime_unavailable(exc: BaseError) -> bool:
    """Return whether a resume failed because the runtime cannot accept it yet."""
    params = getattr(exc, "params", None)
    error_msg = str(params.get("error_msg") or "") if isinstance(params, dict) else ""
    if exc.status == StatusCode.AGENT_TEAM_EXECUTION_ERROR and "before start" in error_msg:
        return True
    return exc.status == StatusCode.DEEPAGENT_RUNTIME_ERROR and (
        "already stopped" in error_msg or "not started" in error_msg
    )


def _interrupt_admission_failure_reason(exc: BaseError, admission_reasons: set[str]) -> str | None:
    """Return the reason when a resume error is a recognized admission rejection."""
    details = exc.details
    if exc.status != StatusCode.DEEPAGENT_RUNTIME_ERROR or not isinstance(details, dict):
        return None
    if details.get("operation") != "interrupt_admission":
        return None
    reason = details.get("reason")
    if not isinstance(reason, str) or reason not in admission_reasons:
        return None
    return reason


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
        self._leader_stop_marker = None
        self._named_checkpoints: dict[str, dict] = {}  # name → {count, description, created_by}
        # Local startup diagnostics, not persisted task/member state: members
        # whose current startup failure the leader has already been told about.
        # One notice per failure episode, cleared when the member starts.
        self._member_startup_failures: set[str] = set()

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
            member_startup_reconciler=self._reconcile_member_startup,
            task_board_probe=self.is_task_board_settled,
            model_group_label_getter=self._model_group_label,
            served_model_recorder=self._record_served_model,
            team_quiet_callback=self._on_team_quiet,
            team_idle_callback=self._on_team_idle_observability,
        )
        # Goal mode wiring, built in ``_setup_agent`` when this member has it on.
        self._goal: TeamGoalCoordinator | None = None
        self._coordination = CoordinationKernel(self)
        self._user_input_delivered: asyncio.Event | None = None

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
        if harness is None:
            return None
        from openjiuwen.agent_teams.external.member_runtime import ExternalHarnessMemberRuntime

        if isinstance(harness, ExternalHarnessMemberRuntime):
            # A third-party harness assembles nothing locally; what the team
            # was assembled with is the spec's own context.
            blueprint = self._configurator.blueprint
            return blueprint.spec.build_context if blueprint is not None else None
        return harness.build_context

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
        caches it on infra (one per name, per process), and reuses it afterwards.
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
        # tiny-agent tool descriptions resolve evolved values through the
        # team backend's cache (it delegates to the workspace manager — the
        # single source every consumer uses). ``None`` keeps the framework
        # default.
        backend = infra.team_backend
        cache = backend.workspace_cache if backend is not None else None
        agent = create_tiny_agent(
            system_prompt=tiny_spec.system_prompt,
            model_name=tiny_spec.model_name,
            model_resolver=infra.tiny_agent_model_resolver,
            default_schema=tiny_spec.default_schema,
            name=tiny_spec.name,
            language=language,
            max_iterations=tiny_spec.max_iterations,
            enable_security_rail=tiny_spec.enable_security_rail,
            cache=cache,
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
                team_logger.debug("[{}] tiny agent dispose failed", self._member_name() or "?", exc_info=True)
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

    def active_input_snapshot(self) -> tuple[object, str] | None:
        snapshot = getattr(self.harness, "active_input_snapshot", None)
        return snapshot() if snapshot is not None else None

    async def announce_task_revisions(self) -> None:
        """Have the member runtime deliver its pending task edit notice now (F_129).

        The member's task notice tracker is the only source of the notice; a
        ``TASK_UPDATED`` event only asks the runtime to speak early. A runtime
        without the capability gets no early notice — the next input carries it.
        """
        from openjiuwen.agent_teams.agent.member_runtime import TaskNoticeAwareRuntime

        harness = self.harness
        if isinstance(harness, TaskNoticeAwareRuntime):
            await harness.announce_task_revisions()

    def arm_user_input_delivery(self) -> asyncio.Event:
        """Start waiting until the next user sentence is handed to this leader."""
        self._user_input_delivered = asyncio.Event()
        return self._user_input_delivered

    async def open_user_goal(self, request: Any) -> None:
        """Make a user request the leader's goal; no-op without goal mode."""
        if self._goal is not None:
            await self._goal.open_user_goal(request)

    def goal_holds_completion(self) -> bool:
        """Whether the leader's open goal forbids declaring the team complete."""
        return self._goal is not None and self._goal.holds_completion()

    def _on_team_quiet(self) -> None:
        """The roster held still for the debounce window."""
        if self._goal is not None:
            self._goal.on_team_quiet()

    def cancel_pending_team_idle_marker(self) -> None:
        """Drop a pending team-idle marker when new input starts a turn."""
        try:
            role = getattr(self, "role", None)
            if role is not None and role != TeamRole.LEADER:
                return
            controller = getattr(self, "_stream_controller", None)
            if controller is not None:
                controller.cancel_team_idle()
        except Exception:
            team_logger.debug("cancel pending team-idle marker failed", exc_info=True)

    def _on_team_idle_observability(self) -> None:
        """Close the current turn's Team root once the team-idle marker lands."""
        try:
            if getattr(self, "role", None) != TeamRole.LEADER:
                return
            team_name = self.team_name or ""
            session_id = self.session_id or ""
            if not session_id:
                from openjiuwen.agent_teams.context import get_session_id

                session_id = get_session_id() or ""
            if not team_name or not session_id:
                return
            from openjiuwen.agent_teams.observability.setup import (
                finalize_team_trace,
                is_initialized,
            )
            from openjiuwen.agent_teams.observability.span_context import get_team_span

            if not is_initialized() or get_team_span(session_id=session_id) is None:
                return
            harness = getattr(self, "harness", None)
            state = getattr(harness, "state", None)
            state_value = getattr(state, "value", state)
            if state_value is not None and state_value != "idle":
                return
            pending_interrupt = getattr(self, "has_pending_interrupt", None)
            if callable(pending_interrupt) and pending_interrupt():
                return
            spawn_manager = getattr(self, "_spawn_manager", None)
            for handle in getattr(spawn_manager, "spawned_handles", {}).values():
                member = getattr(handle, "agent_ref", None)
                member_pending = getattr(member, "has_pending_interrupt", None)
                if callable(member_pending) and member_pending():
                    return
            controller = (
                getattr(harness, "background_task_controller", None)
                if harness is not None
                else getattr(self, "background_task_controller", None)
            )
            has_active = getattr(controller, "has_active_runs", None)
            if callable(has_active) and has_active():
                return
            finalize_team_trace(team_name, session_id=session_id, flush=False)
        except Exception as exc:
            team_logger.debug("[{}] team-idle observability finalize failed: {}", self._member_name() or "?", exc)

    def _setup_goal(self, ctx: TeamRuntimeContext) -> None:
        """Wire goal mode onto the harness the configurator just built."""
        harness = self._configurator.harness
        self._goal = None
        if not isinstance(harness, TeamHarness) or not harness.goal_enabled:
            return
        self._goal = TeamGoalCoordinator(
            role=ctx.role,
            member_name=ctx.member_name or "",
            harness=harness,
            task_manager_getter=lambda: self._configurator.task_manager,
            message_manager_getter=lambda: self._configurator.message_manager,
            registry_getter=lambda: self._state.member_registry,
            leader_name_getter=lambda: ctx.team_spec.leader_member_name if ctx.team_spec else None,
            emit_blocked=self._stream_controller.emit_goal_blocked,
        )

    def note_user_input_delivered(self) -> None:
        """Mark that a user sentence has reached this leader."""
        event = getattr(self, "_user_input_delivered", None)
        if event is not None and not event.is_set():
            event.set()

    def clear_user_input_delivery(self) -> None:
        """Drop the delivery signal so a later review wait starts clean."""
        self._user_input_delivered = None

    def leader_stop(self) -> dict | None:
        if getattr(self.team_backend, "enable_message_delivery_modes", False) is not True:
            return None
        getter = getattr(self.harness, "leader_stop", None)
        return getter() if getter is not None else getattr(self, "_leader_stop_marker", None)

    def set_leader_stop(self, marker: dict | None) -> None:
        setter = getattr(self.harness, "set_leader_stop", None)
        if setter is not None:
            setter(marker)
        else:
            self._leader_stop_marker = marker

    async def deliver_input(
        self,
        content: Any,
        *,
        use_steer: bool = True,
        run_context: RunContext | None = None,
    ) -> None:
        # The runtime's single supervisor serialises inputs: send() starts a
        # round when idle, steers (use_steer) or queues a follow-up when running.
        # No transition-window race, so no manual branch / pending queue here.
        if self.leader_stop() is not None:
            return
        self.cancel_pending_team_idle_marker()
        harness = self.harness
        if harness is None:
            return
        # Only TeamHarness carries a request-local context into its model
        # loop; MemberRuntime.send has no such argument, so an external
        # harness (a leader or member on a third-party CLI) takes the input
        # alone, as resume_interrupt already does.
        if run_context is None or not isinstance(harness, TeamHarness):
            await harness.send(content, immediate=use_steer)
            return
        await harness.send(
            content,
            immediate=use_steer,
            run_context=run_context,
        )

    @property
    def background_task_controller(self) -> Optional[Any]:
        """Return the embedder's background task controller, or None.

        Read side of :meth:`set_background_task_controller` — the spawn path
        reads it off the leader to attach the SAME session-level controller to
        an in-process teammate after its configure, so every member's
        swarmflow runs register in one registry. None before any attach (or
        when no runtime is built yet).
        """
        harness = self.harness
        return harness.background_task_controller if harness is not None else None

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

    def owns_pending_interrupt_answer(self, user_input: Any) -> bool:
        """Return whether this member's pending interrupt fully matches the answer.

        The check only chooses which existing ``resume_interrupt`` to call.
        Admission is still decided by that call's ``DeliverResult``.
        """
        return self._stream_controller.is_valid_interrupt_resume(user_input)

    async def start_agent(self, content: str) -> None:
        await self._start_agent(content)

    async def follow_up(self, content: str) -> None:
        harness = self.harness
        if harness is not None:
            await harness.send(content, immediate=False)

    async def cancel_agent(self) -> None:
        team_logger.debug("[{}] cancel_agent requested", self._member_name() or "?")
        await self._cancel_agent()

    async def pause_agent(self) -> None:
        team_logger.debug("[{}] pause_agent requested", self._member_name() or "?")
        await self.stream_controller.pause_agent()

    async def resume_agent(self, *, query: str | None = None) -> None:
        team_logger.debug("[{}] resume_agent requested", self._member_name() or "?")
        await self.stream_controller.resume_agent(query=query)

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

    async def resume_interrupt(
        self,
        user_input: Any,
        *,
        run_context: RunContext | None = None,
    ) -> DeliverResult:
        """Report actual answer admission, not completion of the resumed tool."""
        self.cancel_pending_team_idle_marker()
        harness = self.harness
        if harness is None:
            return DeliverResult.failure("interrupt_resume_unavailable")
        if isinstance(harness, TeamHarness):
            try:
                await harness.resume_interrupt(user_input, run_context=run_context)
            except BaseError as exc:
                admission_reasons = {
                    "interrupt_resume_busy",
                    "interrupt_resume_unavailable",
                    "interrupt_already_resolved",
                    "unsupported_interactive_input",
                }
                reason = _interrupt_admission_failure_reason(exc, admission_reasons)
                if reason is not None:
                    return DeliverResult.failure(reason)
                if _interrupt_runtime_unavailable(exc):
                    return DeliverResult.failure("interrupt_resume_unavailable")
                raise
        else:
            # External providers retain their own matching and running-input semantics.
            if not self._stream_controller.is_valid_interrupt_resume(user_input):
                return DeliverResult.failure("unsupported_interactive_input")
            if run_context is None:
                await harness.send(user_input)
            else:
                await harness.send(user_input, run_context=run_context)
        return DeliverResult.success()

    async def resume_plan_interrupt(self, user_input: Any) -> None:
        """Preserve plan-event delivery, which has no durable approval-mail retry."""
        if not self._stream_controller.is_valid_interrupt_resume(user_input):
            team_logger.info("[{}] dropping stale interrupt resume input", self._member_name() or "?")
            return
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

    async def configure_async(self, spec: TeamAgentSpec, context: TeamRuntimeContext) -> TeamAgent:
        """Keep sync hosts on the original path and await opt-in provider preparation."""
        if not supports_member_preparation(spec.build_context):
            return self.configure(spec, context)
        self._setup_infra(spec, context)
        await self._configurator.setup_agent_async(spec, context)
        self._finish_agent_setup(spec, context)
        return self

    # ------------------------------------------------------------------
    # Team-specific configuration
    # ------------------------------------------------------------------

    def _setup_infra(self, spec: TeamAgentSpec, ctx: TeamRuntimeContext) -> None:
        self._configurator.setup_infra(
            spec,
            ctx,
            on_teammate_created=self._start_teammate_runtime,
            on_teammate_restarted=self._restart_teammate_runtime,
            on_teammate_stopped=self._stop_teammate_runtime,
            on_before_team_cleaned=self._finalize_team_worktrees_before_clean,
            on_team_cleaned=self._mark_team_cleaned,
            on_team_built=self._mark_team_built,
        )
        # Route the leader's own ``checkpoint()`` tool into the leader-visible
        # namespace. ``set_store_checkpoint_fn`` is otherwise only wired for
        # in-process teammates (see ``inprocess_spawn``); without this the
        # leader's snapshots land in the backend fallback dict and fork
        # resolution never sees them.
        if self.role == TeamRole.LEADER:
            team_backend = self._configurator.team_backend
            if team_backend is not None:
                team_backend.set_store_checkpoint_fn(self.set_checkpoint)
                team_backend.set_checkpoint_list_fn(lambda: self._named_checkpoints)
                team_backend.set_member_model_fn(self._apply_member_model)
                if spec.enable_fork and spec.spawn_mode == "inprocess":
                    team_backend.set_expert_fork_capture(self._capture_expert_fork)

    def _setup_agent(
        self,
        spec: TeamAgentSpec,
        ctx: TeamRuntimeContext,
        *,
        member_runtime: Optional["MemberRuntime"] = None,
    ) -> None:
        # The async ``swarmflow`` tool is wired entirely inside the
        # NativeHarness async-tool framework (configurator builds the worker-model
        # resolver and gates the tool on it); TeamAgent no longer participates.
        self._configurator.setup_agent(
            spec,
            ctx,
            member_runtime=member_runtime,
        )
        self._finish_agent_setup(spec, ctx)

    def _finish_agent_setup(self, spec: TeamAgentSpec, ctx: TeamRuntimeContext) -> None:
        if self.task_manager is not None:
            from openjiuwen.agent_teams.memory.jiuwen import record_jiuwen_task_delivery, submit_jiuwen_task_acceptance

            async def on_task_accepted(event) -> None:
                await submit_jiuwen_task_acceptance(self.harness, event)

            def on_task_delivered(task_id: str, version: str) -> None:
                record_jiuwen_task_delivery(self.harness, task_id, version)

            self.task_manager.set_task_acceptance_listener(on_task_accepted, on_delivery=on_task_delivered)
        if ctx.role == TeamRole.LEADER and ctx.cli_agent:
            # The leader's third-party harness was built by the configurator;
            # its team tools and context tracker need this agent's backend.
            from openjiuwen.agent_teams.spawn.external_leader import bind_external_leader

            bind_external_leader(self, spec, ctx)
        self._setup_goal(ctx)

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

        # Only the leader keeps the team-wide activity view: it is the one
        # role that observes every member's transitions, and the one whose
        # stream the team-idle marker belongs on.
        if ctx.role == TeamRole.LEADER and ctx.member_name:
            self._state.member_registry = MemberActivityRegistry(ctx.member_name)

        self._coordination.setup(role=ctx.role)
        self._register_team_completion_callbacks()
        self._register_reliability_local_sink()
        self._setup_self_unblocked_notice(ctx)

    def _setup_self_unblocked_notice(self, ctx: TeamRuntimeContext) -> None:
        """Wire the direct notice for self-assigned tasks this member unblocks.

        The completer's own ``TASK_UNBLOCKED`` events are dropped by the
        kernel self-filter, so when a completion flips a dependent task to
        PENDING with this same member as assignee, nothing event-driven
        ever reaches it (B_20261215). The notice rides ``deliver_input`` —
        mailbox-free, queued as a follow-up while the closing round is
        still running and read right after it, so it never interrupts the
        member's work.

        Coordinated members (``TEAMMATE`` and ``EXTERNAL_CLI`` — the latter
        runs its TeamAgent in-process with an external CLI runtime whose
        ``send`` carries the same follow-up semantics) plus bridge avatars
        get the listener. The rest never need it: the leader cannot be an
        assignee, a live human's ready tasks are auto-started by the task
        manager (their notice rides the HITT channel), passive humans have
        no avatar, host-managed members cannot be assigned tasks, and
        swarmflow workers never claim. Scheduled dispatch hands unblocked
        work over through the scheduler's start+handoff channel — a second
        direct notice there would double-deliver.
        """
        task_manager = self.task_manager
        if task_manager is None:
            return
        if not (ctx.role.is_coordinated_member or ctx.role == TeamRole.BRIDGE_AGENT):
            return
        if task_manager.dispatch_mode != "autonomous":
            return

        from openjiuwen.agent_teams.inbound_render import render_event

        async def on_self_unblocked(tasks: list) -> None:
            lines = "\n".join(f"- {task.task_id} · {task.title or ''}" for task in tasks)
            body = t("dispatcher.task_unblocked_to_self", tasks=lines)
            await self.deliver_input(render_event(kind="task-unblocked", body=body), use_steer=False)

        task_manager.set_self_unblocked_listener(on_self_unblocked)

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
        messager self-filter would drop. The handler's pending route notices
        (the leader's own model-group switches) are bound the same way: the
        rail folds them into the leader's next admitted input. Runs after the
        dispatcher is built, mirroring ``_register_team_completion_callbacks``.
        No-op when the harness, dispatcher, or reliability handler is absent
        (reliability disabled, or a non-leader member whose rail has no local
        reporter).
        """
        harness = self._configurator.harness
        dispatcher = self._coordination.dispatcher
        if harness is None or dispatcher is None:
            return
        handler = getattr(dispatcher, "reliability", None)
        if handler is None:
            return
        from openjiuwen.agent_teams.reliability.pending_rail import PendingReliabilityRail
        from openjiuwen.agent_teams.reliability.rail import ReliabilityRail

        # The pending rail is not a ReliabilityRail subclass (it becomes one
        # after the deferred build), so it needs its own lookup; its binding
        # methods cache until the build completes.
        for rail_type in (ReliabilityRail, PendingReliabilityRail):
            for rail in harness.find_rails(rail_type):
                rail.bind_local_sink(handler.handle_local_anomaly)
                rail.bind_route_notice_source(handler.take_pending_route_notices)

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

    def apply_session_model(self, model: Any, old_name: str, *, pool: Optional[list] = None) -> None:
        """Move the team to ``model``, the model selected for the current request.

        Leader only. Roles that followed ``old_name`` follow ``model`` from now
        on, so a member started later runs on it. A pool, when given, replaces
        the team's. The leader's spec and context are then saved to the
        checkpoint. The running agents are not changed here: see
        ``harness.replace_model``.
        """
        spec = self.spec
        ctx = self.runtime_context
        if spec is None or ctx is None or self.role != TeamRole.LEADER:
            return
        for agent_spec in spec.agents.values():
            if agent_spec.model is not None and _model_config_name(agent_spec.model) == old_name:
                agent_spec.model = model.model_copy(deep=True)
        model_name = _model_config_name(model)
        if model_name:
            spec.leader.model_name = model_name
        if ctx.member_model is not None:
            ctx.member_model = model.model_copy(deep=True)
        if pool is not None:
            self.update_model_pool(list(pool))
        else:
            self.persist_team_state()

    def apply_member_model(self, model: Any, *, client: Any = None) -> None:
        """Run this member on ``model`` from its next round on, without a restart.

        No round may be running. The spec the member is rebuilt from follows
        as well. ``client`` is a model client already built from ``model``;
        one is built here when none is given.
        """
        ctx = self.runtime_context
        if ctx is not None and ctx.member_model is not None:
            ctx.member_model = model.model_copy(deep=True)
        harness = self.harness
        if harness is not None:
            if client is None:
                harness.replace_model(model)
            else:
                harness.replace_model(model, client=client)

    def persist_team_state(self) -> None:
        """Save the leader's current spec and runtime context to the checkpoint."""
        if self.role != TeamRole.LEADER:
            return
        team_session = self._session_manager.team_session
        if team_session is not None:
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

    @contextmanager
    def _observability_execution_scope(self, session: Any) -> Iterator[None]:
        """Bind the concrete Team member identity for trajectory attribution.

        Every span opened while a member round runs carries the member's
        ``openjiuwen.execution.subject.*`` block, so the trajectory viewer can
        group the member's model / tool records into one lane (the leader gets
        ``team_leader``, teammates ``team_member``).
        """
        session_getter = getattr(session, "get_session_id", None)
        session_id = str(session_getter() if callable(session_getter) else (self.session_id or ""))
        from openjiuwen.agent_teams.extensions.completion import team_capture_scope

        subject = self.observability_execution_subject(session_id)
        with execution_subject_scope(subject), team_capture_scope(self, session_id):
            yield

    def observability_execution_subject(self, session_id: str = "") -> ExecutionSubject:
        """Return the stable trajectory owner identity for this Team member."""
        member_name = str(self.member_name or self.card.name or self.card.id)
        return team_member_execution_subject(
            session_id=session_id,
            team_name=str(self.team_name or ""),
            member_name=member_name,
            display_name=str(getattr(self.runtime_context, "display_name", "") or member_name),
            is_leader=self.role == TeamRole.LEADER,
        )

    async def invoke(self, inputs, session=None):
        team_logger.info("[{}] invoke start, role={}", self._member_name() or "?", self.role.value)
        self.cancel_pending_team_idle_marker()
        self._stream_controller.stream_queue = asyncio.Queue()
        raw_query, routed_payloads = self._prepare_initial_input(inputs)
        with self._observability_execution_scope(session):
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
                    # Team markers (team.idle / team.completed / ...) carry no
                    # agent content; a non-streaming caller wants the last thing
                    # the agent actually produced, not the framework's bookkeeping.
                    if is_team_event_marker(chunk):
                        continue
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
        team_logger.info("[{}] stream start, role={}", self._member_name() or "?", self.role.value)
        self.cancel_pending_team_idle_marker()
        self._stream_controller.stream_queue = asyncio.Queue()
        raw_query, routed_payloads = self._prepare_initial_input(inputs)
        with self._observability_execution_scope(session):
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
                async for chunk in self._consume_stream_queue():
                    yield chunk
            finally:
                await self._coordination.finalize_round()

    async def stream_runtime(self, session=None):
        """Start this member's runtime with no user input and stream its output.

        Shares the run-cycle skeleton of :meth:`stream` minus every
        input-related step: no ``_prepare_initial_input`` (no memory query,
        no initial leader route) and no first-round user message -- the
        runtime only binds the session, restores persisted state, starts the
        coordination bus and delivers pending mailbox / task work. Hosts
        that need to submit an interrupt answer wait for the
        ``team.recovered`` marker on this stream and then deliver it through
        the interact entry.
        """
        team_logger.info("[{}] runtime stream start, role={}", self._member_name() or "?", self.role.value)
        self._stream_controller.stream_queue = asyncio.Queue()
        # No input means no pending query: keep the memory pipeline's view of
        # this run cycle empty instead of leaking the previous round's query.
        self._state.pending_user_query = ""
        with self._observability_execution_scope(session):
            await self._coordination.start(session)
            try:
                await self._coordination.enqueue_initial_mailbox_poll()
                await self._coordination.enqueue_initial_task_poll()
                async for chunk in self._consume_stream_queue():
                    yield chunk
            finally:
                await self._coordination.finalize_round()

    async def _consume_stream_queue(self):
        while True:
            chunk = await self._stream_controller.stream_queue.get()
            if chunk is None:
                break
            yield chunk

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
        """
        await self._stop_coordination(on_quiesced=on_quiesced)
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

    async def shutdown_self(self, *, force: bool = False) -> None:
        """Settle this member's retire request now.

        The terminal state is ``retire_target`` of the lifetime policy on the
        member's own row: SHUTDOWN for resident members (and always under
        ``force``), DORMANT for a task-scoped member declared with
        ``lifetime="dormant"`` (F_118). Either way the runtime goes away; only
        the roster row's meaning differs.
        """
        member_name = self._member_name() or "?"
        team_logger.info("[{}] shutdown_self requested (force={})", member_name, force)
        # Stop this member's swarmflow runs BEFORE the stream unwind. The
        # unwind path (finalize_round -> harness.stop -> native.stop) bare-
        # cancels in-flight async tools: the run task dies with no terminal
        # event and no journal record, and its finally deregisters the
        # ticket — so the dispose-time stop_by_owner arrives to an empty
        # registry and the workflow card stays "running" forever. Stopping
        # through the session-level controller first unwinds each owned run
        # properly (abort event + terminal progress + journal record) while
        # the tickets are still live. The controller is the team-level
        # registry (run -> handle, handle.owner_member), so this does not
        # depend on the member's own harness at all.
        controller = self.background_task_controller
        if controller is not None and member_name != "?":
            try:
                await controller.stop_by_owner(member_name, include_paused=True)
            except Exception:
                team_logger.warning(
                    "[{}] pre-unwind stop of owned swarmflow runs failed; continuing",
                    member_name,
                    exc_info=True,
                )
        await self._stream_controller.cooperative_cancel()
        target = await self.resolve_retire_target(force=force)
        self._state.retired_status = target
        if self._state.team_member is not None:
            try:
                await self._state.team_member.update_status(target)
            except Exception as e:
                team_logger.debug(
                    "[{}] post-clean status update failed (expected): {}",
                    member_name,
                    e,
                )
        await self._dispose_tiny_agents()
        self._close_stream()

    @property
    def retired_status(self) -> MemberStatus | None:
        """Terminal status this member settled itself into, or None (see ``finalize_member``)."""
        return self._state.retired_status

    async def resolve_retire_target(self, *, force: bool = False) -> MemberStatus:
        """SHUTDOWN or DORMANT, from this member's persisted lifetime policy."""
        backend = self.team_backend
        name = self._member_name()
        lifetime = None
        if backend is not None and name and not force:
            try:
                lifetime = await backend.get_member_lifetime(name)
            except Exception as exc:
                team_logger.debug("[{}] lifetime lookup failed; settling to SHUTDOWN: {}", name, exc)
        return retire_target(lifetime, force=force)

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

    async def conclude_completed_round(self, member_count: int, task_count: int) -> bool:
        """Close the completed leader stream unless a local interrupt is pending.

        Drives the auto-pause path for a completed persistent team: closing
        the stream makes the Runner's stream loop break on the None sentinel
        and call ``manager.finalize``, which pauses the team. The marker
        chunk lets the SDK consumer distinguish a completion-driven end from
        an error/cancel end. Best-effort and idempotent -- the completion
        handler's rising-edge guard ensures one call per completion. The
        pending check and stream close do not yield to another member.
        """
        if self.has_pending_interrupt():
            return False
        for handle in self._spawn_manager.spawned_handles.values():
            member = getattr(handle, "agent_ref", None)
            if member is not None and member.has_pending_interrupt():
                return False
        team_logger.info(
            "[{}] concluding completed round: {} member(s), {} task(s)",
            self._member_name() or "?",
            member_count,
            task_count,
        )
        self._stream_controller.emit_completion_and_close(member_count, task_count)
        return True

    async def _start_agent(self, initial_message: Any) -> None:
        harness = self.harness
        if harness is not None:
            await harness.send(initial_message)

    def _prepare_initial_input(self, inputs):
        """Prepare routing and cache only non-group input for the memory pipeline."""
        from openjiuwen.agent_teams.interaction.payload import GroupChatMessage

        raw_query = (inputs.get("query") or "") if isinstance(inputs, dict) else ("" if inputs is None else str(inputs))
        payloads = self._initial_leader_route_payloads(inputs)
        is_group_input = payloads and isinstance(payloads[0], GroupChatMessage)
        self._state.pending_user_query = "" if is_group_input else raw_query
        return raw_query, payloads

    def _initial_leader_route_payloads(self, inputs) -> list["InteractPayload"] | None:
        """Route initial structured group input and existing text directives."""
        if self.role != TeamRole.LEADER or self.team_backend is None:
            return None

        from openjiuwen.agent_teams.interaction.payload import GroupChatMessage
        from openjiuwen.agent_teams.interaction.router import parse_interact_str

        raw_query = inputs.get("query", inputs) if isinstance(inputs, dict) else inputs
        group_input = GroupChatMessage.from_wire(raw_query)
        if group_input is not None:
            return [group_input]
        if not isinstance(raw_query, str) or not raw_query:
            return None
        parsed = parse_interact_str(raw_query)
        if parsed and any(not isinstance(payload, GodViewMessage) for payload in parsed):
            return parsed
        return None

    async def _dispatch_initial_leader_route(self, payloads: list["InteractPayload"]) -> None:
        """Dispatch a leader-run initial routed input without starting leader LLM."""
        from openjiuwen.agent_teams.runtime.manager import TeamRuntimeManager

        result = await TeamRuntimeManager.dispatch_payloads(self, payloads)
        if result.ok:
            from openjiuwen.agent_teams.interaction.payload import GroupChatMessage
            from openjiuwen.agent_teams.schema.stream import TeamOutputSchema

            if isinstance(payloads[0], GroupChatMessage):
                await self._stream_controller.stream_queue.put(TeamOutputSchema(
                    type="message", index=0,
                    payload={"event_type": "team.group_message.accepted", **(result.data or {})},
                    source_member=self._member_name(), role=self.role,
                ))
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
        # The leader's own transitions never come back as events (the
        # messager self-filter drops them), so this is the only place they
        # can enter the activity view. Fold them in even when the DB write
        # above was a no-op: before ``build_team`` the leader has no row, but
        # it is still a member of its own team as far as idleness goes.
        await self.observe_member_status(self._member_name() or "", status)

    def _model_group_label(self) -> Optional[str]:
        """Name of the team's model group; ``None`` outside a model-group pool."""
        backend = self.team_backend
        return backend.model_group_label() if backend is not None else None

    async def _record_served_model(self, model_name: str) -> bool:
        """Persist the model the model group just routed this member to."""
        backend = self.team_backend
        member_name = self._member_name()
        if backend is None or not member_name:
            return False
        return await backend.db.member.update_member_served_model(member_name, backend.team_name, model_name)

    async def observe_member_status(self, member_name: str, status: MemberStatus) -> None:
        """Record a member's status and drive the debounced team-idle marker.

        The single decision point for team idleness, fed from two sides: this
        agent's own status transitions (``_update_status``) and every other
        member's ``MEMBER_*`` events (``MemberHandler``). The registry decides
        whether a marker is owed; the stream controller owns the timer that
        delivers it after the quiet has held. No-op on non-leader roles, which
        hold no registry.

        Args:
            member_name: The member whose status is being observed.
            status: Its current status.
        """
        registry = self._state.member_registry
        if registry is None or not member_name:
            return
        signal = registry.record(member_name, status)
        if signal is IdleSignal.SCHEDULE:
            self._stream_controller.schedule_team_idle()
        elif signal is IdleSignal.CANCEL:
            self._stream_controller.cancel_team_idle()

    async def is_task_board_settled(self) -> bool:
        """Return whether the team's task board holds no open task.

        The second half of the team-idle judgement: members having stopped
        only says nobody is moving *right now*, which a team mid-handoff also
        satisfies. A board whose every task is terminal (completed or
        cancelled), or that has no task at all, is what makes the quiet mean
        "there is nothing left to move".

        One aggregate COUNT, not a full task load — this runs on every idle
        edge that survives the debounce window. A member with no backend has
        no board either, so its board is trivially settled; a database error
        answers False, which merely holds the marker back rather than
        announcing an idleness this process could not confirm.

        Returns:
            True when no non-terminal task exists, False otherwise.
        """
        backend = self.team_backend
        if backend is None:
            return True
        try:
            _, non_terminal = await backend.db.task.count_tasks_terminality(backend.team_name)
        except Exception as e:
            team_logger.warning(
                "[{}] failed to probe the task board for team idleness: {}",
                self._member_name() or "?",
                e,
            )
            return False
        return non_terminal == 0

    async def seed_member_registry(self) -> None:
        """Re-baseline the leader's activity view from the team database.

        Called once per run cycle before this agent reports itself READY, so
        a cold start, a resume and a recover all begin from what the database
        actually holds rather than from whatever the previous cycle left in
        memory. A team that has not been built yet, or one with no member rows,
        seeds an empty roster — that is an ordinary state, not an error, and
        the leader itself is kept in the roster regardless.
        """
        registry = self._state.member_registry
        backend = self.team_backend
        if registry is None or backend is None:
            return
        try:
            rows = await backend.db.member.get_team_members(backend.team_name)
        except Exception as e:
            team_logger.warning(
                "[{}] failed to seed member activity registry: {}",
                self._member_name() or "?",
                e,
            )
            return
        seeded: dict[str, MemberStatus] = {}
        for row in rows:
            status = parse_member_status(row.status)
            if status is not None:
                seeded[row.member_name] = status
        registry.seed(seeded)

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

    async def _reconcile_member_startup(self) -> None:
        """Start members the board has work for but nobody ever launched.

        The backstop behind the task-creation path's own auto-start, running
        on the leader's round-idle edge: whatever this round intended is now
        fully expressed, so a roster still parked at UNSTARTED while the board
        holds open work is a gap the code closes rather than one the model has
        to notice. Registration and startup are deliberately separate
        (``spawn_teammate`` only writes a DB row), which leaves exactly this
        window open when nothing on the round happened to walk the startup
        funnel.

        Leader-only: nobody else owns a roster. The board is probed first
        because a team with no open task has nothing to be started *for* —
        a leader may well register members ahead of the work. That probe is
        one aggregate COUNT, and ``autostart_unstarted`` is a no-op once the
        UNSTARTED set is empty, so a settled team pays almost nothing per
        round. Best-effort throughout: this runs on a teardown-adjacent edge,
        and a failure here must not stop the completion poll behind it.
        """
        if self.role != TeamRole.LEADER:
            return
        backend = self.team_backend
        if backend is None:
            return
        try:
            _, non_terminal = await backend.db.task.count_tasks_terminality(backend.team_name)
            if non_terminal == 0:
                return
            started = await backend.autostart_unstarted()
        except Exception as e:
            team_logger.error(
                "[{}] round-idle member startup reconcile failed: {}",
                self._member_name() or "?",
                e,
                exc_info=True,
            )
            return
        if started:
            team_logger.info(
                "[{}] round-idle reconcile started members: {}",
                self._member_name() or "?",
                started,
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
        await agent.configure_async(spec, context)
        return agent

    async def _on_teammate_created(self, teammate_id: str):
        team_logger.info("[%s] on_teammate_created: %s", self._member_name() or "?", teammate_id)

        # ── Resolve fork context ──
        fork_ctx: ForkContext | None = None
        fork_info = None
        if self.team_backend is not None:
            fork_info = self.team_backend.pending_fork_on_spawn(teammate_id)
            team_logger.debug(
                "[fork] _on_teammate_created: member=%s requested=%s checkpoints=%s spawned_handles=%s",
                teammate_id,
                bool(fork_info),
                list(self._named_checkpoints.keys()),
                list(self._spawn_manager.spawned_handles.keys()),
            )
            if fork_info and "snapshot" in fork_info:
                if fork_info["session_id"] == self.session_id:
                    fork_ctx = fork_info["snapshot"]
            elif fork_info:
                try:
                    native = self._resolve_fork_native(fork_info.get("source"))
                    team_logger.debug(
                        "[fork] resolve_fork_native: source=%s native=%s",
                        fork_info.get("source"),
                        type(native).__name__ if native else "None",
                    )
                    if native is not None:
                        fork_value = fork_info["fork"]
                        is_named = isinstance(fork_value, str) and fork_value not in ("true", "false")
                        # Default mode: live fork → full; named fork → before
                        # (preserves the legacy truncation behaviour).
                        fork_mode = fork_info.get("fork_mode") or ("full" if not is_named else "before")
                        ckpt_record = self._named_checkpoints.get(fork_value) if is_named else None
                        ckpt_idx = ckpt_record["count"] if ckpt_record else None

                        # Creator/fork_source mismatch: the recorded count is only
                        # meaningful for its creator's context. Only applies when
                        # the mode actually consumes the checkpoint index.
                        mode_uses_ckpt = fork_mode in (
                            "before",
                            "after",
                            "keep_before_compact_after",
                            "keep_after_compact_before",
                        )
                        if is_named and mode_uses_ckpt and ckpt_record is not None:
                            source_name = fork_info.get("source") or self._member_name()
                            creator = ckpt_record.get("created_by") or ""
                            if creator and creator != source_name:
                                team_logger.warning(
                                    "[fork] checkpoint '%s' created by '%s' but "
                                    "fork_source='%s'; the index belongs to another "
                                    "member and may not fit this source's context",
                                    fork_value,
                                    creator,
                                    source_name,
                                )
                                # The recorded count is only meaningful for its
                                # creator's context. Falling back to full keeps the
                                # behaviour consistent with the leader notification.
                                ckpt_idx = None
                                await self._notify_fork_name_not_found(
                                    teammate_id,
                                    fork_value,
                                    detail=t(
                                        "checkpoint.fork_source_mismatch",
                                        creator=creator,
                                        source=source_name,
                                    ),
                                )

                        # Build the fork context by mode. Compact modes capture
                        # the full source and let ``compact_context`` trim it,
                        # so the split index still matches the injected context.
                        fork_ctx = ForkContext.from_agent(native)
                        if not is_named:
                            # Live fork: the only meaningful mode is full.
                            if fork_mode != "full":
                                team_logger.warning(
                                    "[fork] fork_mode=%s ignored for live fork member=%s; using full context",
                                    fork_mode,
                                    teammate_id,
                                )
                        elif fork_mode == "full":
                            # Named fork with full mode: ignore the checkpoint index.
                            pass
                        elif ckpt_idx is None:
                            if ckpt_record is None:
                                # Genuinely unknown name: warn + notify. A
                                # creator/fork_source mismatch also lands here
                                # (ckpt_idx cleared above) but has already been
                                # warned and notified with the detail.
                                team_logger.warning(
                                    "[fork] checkpoint '%s' not found for member=%s; falling back to full context",
                                    fork_value,
                                    teammate_id,
                                )
                                await self._notify_fork_name_not_found(teammate_id, fork_value)
                        elif fork_mode == "before":
                            fork_ctx = ForkContext.from_agent(
                                native,
                                checkpoint=ckpt_idx,
                            )
                        elif fork_mode == "after":
                            fork_ctx = ForkContext.from_agent(
                                native,
                                checkpoint=ckpt_idx,
                                keep="after",
                            )
                        elif fork_mode == "keep_before_compact_after":
                            fork_ctx = ForkContext.from_agent(native)
                            fork_ctx.compact_split = ckpt_idx
                            fork_ctx.compact_direction = "after"
                        elif fork_mode == "keep_after_compact_before":
                            fork_ctx = ForkContext.from_agent(native)
                            fork_ctx.compact_split = ckpt_idx
                        else:
                            team_logger.warning(
                                "[fork] unknown fork_mode '%s' for member=%s; using full context",
                                fork_mode,
                                teammate_id,
                            )
                        team_logger.debug(
                            "[fork] ForkContext created: msgs=%d empty=%s",
                            len(fork_ctx.messages),
                            fork_ctx.is_empty(),
                        )
                        team_logger.info(
                            "[fork] %s into %s (msgs=%d)%s",
                            "compacted fork"
                            if fork_ctx.compact_split is not None
                            else "checkpoint fork"
                            if is_named and fork_mode != "full"
                            else "live fork",
                            teammate_id,
                            len(fork_ctx.messages),
                            f" split_at={fork_ctx.compact_split}" if fork_ctx.compact_split is not None else "",
                        )
                except Exception as exc:  # noqa: BLE001 - never let fork capture block the spawn
                    team_logger.warning(
                        "[fork] fork capture failed for member=%s: %s; spawning without inherited context",
                        teammate_id,
                        exc,
                    )
                    fork_ctx = None

        ctx = await self._spawn_manager.build_context_from_db(teammate_id)
        if ctx is None:
            return
        # Record who this member inherited its context from, so the target's
        # identity block can carry a conversion notice (rendered by
        # ``TeamContextTracker``). Only meaningful when fork inheritance
        # actually delivered messages — an empty fork context (capture yielded
        # nothing) means nothing was inherited, so no notice.
        if fork_ctx is not None and not fork_ctx.is_empty():
            ctx.fork_source = fork_info.get("source") or self._member_name()
        # No first-start message: a member's DB ``prompt`` is its private
        # system-prompt addendum (carried on ``ctx.member_prompt``), not a
        # startup instruction. Members come up subscribed-only and receive
        # real work from the leader via send_message / task assignment.
        await self.spawn_teammate(
            ctx,
            initial_message=None,
            session=self.session_id,
            spawn_config=SpawnConfig(health_check_timeout=30, health_check_interval=50),
            fork_from=fork_ctx,
        )
        if fork_info:
            self.team_backend.consume_fork_on_spawn(teammate_id)

    def _capture_expert_fork(self, source_name: str) -> ForkContext:
        """Capture self live, or fork another native member at its completed turn."""
        native = self._resolve_fork_native(source_name)
        if native is None:
            raise ValueError(f"Fork source '{source_name}' must be a running in-process native member")
        if source_name != self._member_name():
            try:
                return native.capture_completed_turn_fork()
            except ValueError as exc:
                raise ValueError(f"Fork source '{source_name}': {exc}") from exc
        snapshot = ForkContext.from_agent(native)
        if snapshot.is_empty():
            raise ValueError(f"Fork source '{source_name}' has no conversation context to inherit")
        return snapshot

    def _resolve_fork_native(self, source_name: str | None):
        """Return the DeepAgent of a named member, or leader's own."""
        if source_name is None or source_name == self._member_name():
            agent = self
        else:
            agent = self._spawn_manager.lookup_inprocess_agent(source_name)
        if agent is not None:
            get_deep_agent = getattr(agent.resources.harness, "get_deep_agent", None)
            if get_deep_agent is not None:
                return get_deep_agent()

        team_logger.warning(
            "[fork] fork source '%s' not found or not in-process "
            "(leader=%s, spawned=%s)",
            source_name,
            self._member_name() or "?",
            list(self._spawn_manager.spawned_handles.keys()),
        )
        return None

    async def _notify_fork_name_not_found(
        self,
        member: str,
        fork_name: str,
        *,
        detail: str = "",
    ) -> None:
        """Surface a wrong fork checkpoint name to the leader.

        The spawn still proceeds with a full-context fallback, but the
        leader is told which name was requested and which names actually
        exist, so a naming mismatch (missing name, or a name whose creator
        does not match ``fork_source``) is no longer silent.
        """
        available = ", ".join(sorted(self._named_checkpoints)) or "（无）"
        try:
            await self.message_manager.send_message(
                content=t(
                    "checkpoint.fork_not_found",
                    fork=fork_name,
                    member=member,
                    available=available,
                    detail=detail,
                ),
                to_member_name=self._member_name(),
            )
        except Exception as exc:  # noqa: BLE001 - best-effort, never block the spawn
            team_logger.warning(
                "[fork] failed to notify leader about missing checkpoint '%s': %s",
                fork_name,
                exc,
            )

    def share_checkpoints_with(self, other: "TeamAgent") -> None:
        """Share the leader's checkpoint namespace with another agent."""
        other.set_checkpoints_from(self._named_checkpoints)

    def share_workspace_cache_with(self, other: "TeamAgent") -> None:
        """Share the team-level workspace manager with an in-process teammate.

        The leader owns one ``TeamWorkspaceManager`` (and its resident
        ``WorkspaceCache``, built once at assembly). In-process teammates
        reuse the same manager by reference — mirroring
        ``share_checkpoints_with`` — so their ``_assemble_member_workspace``
        reuse check hits the leader's cache and they do **not** build their
        own. Must run **before** ``teammate.configure(...)``:
        afterwards the teammate has already created its own manager.
        """
        own = self._configurator.workspace_manager
        if own is not None:
            other.attach_workspace_manager(own)

    def attach_workspace_manager(self, manager: TeamWorkspaceManager | None) -> None:
        """Adopt a shared workspace manager (in-process member share).

        Called by the leader's ``share_workspace_cache_with`` — the teammate
        reuses the leader's manager (and its resident ``WorkspaceCache``) by
        reference instead of building its own.
        """
        self._configurator.workspace_manager = manager

    def share_swarmflow_with(self, other: "TeamAgent") -> None:
        """Share the team-level swarmflow infrastructure with an in-process teammate.

        The leader constructs the shared swarmflow objects (governor /
        budget ledger / model resolver / base specs / expert table) once at
        its setup; in-process teammates reuse the same instance by reference
        — mirroring ``share_workspace_cache_with`` — so concurrent runs from
        any member draw down one budget pool under one L1/L3 authority.
        Must run **before** ``teammate.configure(...)``: afterwards the
        teammate's setup has already run without it.
        """
        own = self._configurator.swarmflow
        if own is not None:
            other.attach_swarmflow(own)

    def attach_swarmflow(self, infra: SwarmflowInfra | None) -> None:
        """Adopt the shared team-level swarmflow infrastructure (in-process member share).

        Called by the leader's ``share_swarmflow_with`` — the
        teammate's ``setup_agent`` reads the injected instance instead of
        constructing its own (construction is leader-only; a member without
        injection keeps every field empty).
        """
        self._configurator.swarmflow = infra

    def invalidate_workspace_cache(self) -> None:
        """Drop resident evolvable-workspace values so the next run re-reads.

        Called from ``RuntimeManager.finalize`` on the pause path (the run
        boundary). The cache instance survives — it lives on
        the workspace manager, which the pool entry keeps across a pause —
        but its dicts are cleared, so the resumed run's first read-side
        ``get*`` re-reads the md files the evolution party may have edited
        in between. No file IO here; pure dict clear. No-op when no cache is
        attached (single-agent / evolution disabled / pre-assembly).
        """
        manager = self._configurator.infra.workspace_manager
        if manager is not None and manager.workspace_cache is not None:
            manager.workspace_cache.invalidate()

    def set_checkpoint(
        self,
        name: str,
        count: int,
        *,
        description: str = "",
        created_by: str | None = None,
    ) -> dict | None:
        """Store a named checkpoint.

        Checkpoint names are **team-globally unique**: a name that already
        exists — regardless of who created it — is rejected and the existing
        record is returned (``None`` on success). The leader also mirrors the
        full mapping into the session's per-team namespace so it survives
        process restart. Persistence is deferred to the run cycle's
        ``post_run`` (no explicit flush), matching allocator / lifecycle /
        pending_resume semantics.

        Returns:
            ``None`` when stored; the existing record on a name conflict.
        """
        existing = self._named_checkpoints.get(name)
        if existing is not None:
            return existing
        self._named_checkpoints[name] = {
            "count": count,
            "description": description or "",
            "created_by": created_by or "",
        }
        if self.role == TeamRole.LEADER:
            self._merge_checkpoints_into_session()
        return None

    def _merge_checkpoints_into_session(self) -> None:
        """Mirror the current checkpoint mapping into the bound team session.

        Sync-only and best-effort: a failure must never break a model call.
        The durable write happens at run-cycle ``post_run``.
        """
        session = self._session_manager.team_session
        team_name = self._configurator.team_name
        if session is None or team_name is None:
            return
        from openjiuwen.agent_teams.runtime.metadata import merge_team_checkpoints

        try:
            merge_team_checkpoints(session, team_name, dict(self._named_checkpoints))
        except Exception as exc:  # noqa: BLE001 - never break a model call over a mirror write
            team_logger.warning(
                "[{}] failed to mirror checkpoints into session: {}",
                self._member_name() or "?",
                exc,
            )

    def set_checkpoints_from(self, source: dict[str, dict]) -> None:
        """Replace this agent's checkpoint namespace with *source*."""
        self._named_checkpoints = source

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
        await self._persist_team_db_state(TEAM_DB_STATE_CREATED)
        # F_62: build_team may have chosen scheduled dispatch — arm the
        # scheduler now, before any teammate spawn or task creation.
        await self._coordination.notify_team_built()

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
        fork_from: ForkContext | None = None,
    ):
        return await self._spawn_manager.spawn_teammate(
            ctx,
            initial_message=initial_message,
            session=session,
            spawn_config=spawn_config,
            fork_from=fork_from,
        )

    async def _report_member_startup_failure(self, member_name: str, error: Exception) -> None:
        """Notify the leader once per failure episode of ``member_name``, without raising.

        The episode, not the error text, is the dedup key: the notice wakes the
        leader, and its round-idle reconcile retries the start. Keying on text
        would let any error carrying a timestamp, path or duration re-notify on
        every retry and keep the leader looping.
        """
        if member_name in self._member_startup_failures:
            return
        if self.harness is None:
            # deliver_input would drop the notice silently; leave the episode
            # open so the next failure is reported once the runtime exists.
            team_logger.warning("Leader runtime unavailable; startup failure of {} not notified", member_name)
            return
        reason = f"{type(error).__name__}: {error}"[:1200]
        self._member_startup_failures.add(member_name)
        try:
            await self.deliver_input(t("team.member_startup_failed", member_name=member_name, reason=reason))
        except Exception:
            self._member_startup_failures.discard(member_name)
            team_logger.error("Failed to notify leader of member startup failure: {}", member_name, exc_info=True)

    async def _start_teammate_runtime(self, member_name: str) -> None:
        """Spawn a teammate for the startup funnel, reporting a failed spawn to the leader.

        Every startup path (send_message, create_task, interact, scheduler,
        peer wake-up, round-idle reconcile) spawns through this callback, so
        the notice names the member that actually failed. The error is
        re-raised so ``startup_member`` rolls the CAS back.
        """
        try:
            await self._on_teammate_created(member_name)
        except Exception as exc:
            await self._report_member_startup_failure(member_name, exc)
            raise
        self._member_startup_failures.discard(member_name)

    async def auto_start_member(self, member_name: str) -> bool:
        """Start an UNSTARTED member or recover an ERROR member.

        Best-effort: failure is logged but does not raise.
        Returns True if the member was started or restarted.
        """
        backend = self.team_backend
        if backend is None or not backend.is_leader:
            return False
        try:
            started = await backend.startup_member(member_name, on_created=self._start_teammate_runtime)
            if not started:
                started = await backend.recover_member(member_name)
        except Exception as exc:
            team_logger.error("auto_start_member({}) failed: {}", member_name, exc)
            return False
        if started:
            team_logger.info("Auto-started member via interact: {}", member_name)
        return started

    async def _restart_teammate_runtime(self, member_name: str) -> bool:
        """Replace a failed teammate runtime without replaying its first prompt.

        A restart that exhausts its retries is reported to the leader like a
        failed first start; ``restart_teammate`` itself swallows the error.
        """

        async def report(error: Exception) -> None:
            await self._report_member_startup_failure(member_name, error)

        restarted = await self._spawn_manager.restart_teammate(member_name, on_failed=report)
        if restarted:
            self._member_startup_failures.discard(member_name)
        return restarted

    async def _stop_teammate_runtime(self, member_name: str) -> None:
        """Remove a failed teammate's stale runtime handle."""
        await self._spawn_manager.cleanup_teammate(member_name)

    async def _apply_member_model(self, member_name: str, builtin_model: "MemberBuiltinModel") -> bool:
        """Switch a running external-CLI member to a built-in model.

        Returns:
            True when the member runs in this process and switched; False when
            it is not running here, so the persisted choice applies at its next
            start.
        """
        from openjiuwen.agent_teams.external.member_runtime import ExternalHarnessMemberRuntime
        from openjiuwen.harness_protocol import ModelSelection

        agent = self._spawn_manager.lookup_inprocess_agent(member_name)
        runtime = agent.resources.harness if agent is not None else None
        if not isinstance(runtime, ExternalHarnessMemberRuntime):
            return False
        selection = ModelSelection(model=builtin_model.model, effort=builtin_model.effort)
        return await runtime.set_model_selection(selection)

    async def auto_start_all(self) -> list[str]:
        """Start all UNSTARTED members via TeamBackend.startup.

        Only the interact broadcast (``@all`` / untargeted operator message)
        calls this, so task-scoped members with no open task are started too:
        the broadcast is addressed to them as well.

        Best-effort: failure is logged but does not raise.
        Returns list of member names that were started.
        """
        backend = self.team_backend
        if backend is None or not backend.is_leader:
            return []
        try:
            started = await backend.startup(on_created=self._start_teammate_runtime, include_idle_task_scoped=True)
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

    async def recover_stopped_approval_members(self) -> None:
        await self._recovery_manager.recover_stopped_approval_members()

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
                round-trip. Its context seed replaces the checkpoint seed too,
                so later process spawns reconstruct the same platform context.
                When omitted the recovered spec is used as-is
                (rebuilding context from its seed).

        Raises:
            ValueError: When the session has no bucket for ``team_name`` or
                the bucket is missing the leader spec.
        """
        agent, spec, context, bucket = cls._recovery_inputs(session, team_name, runtime_spec)
        agent.configure(spec, context)
        return cls._finish_recovery(agent, session, team_name, bucket)

    @classmethod
    async def recover_from_session_async(cls, session: Any, team_name: str, runtime_spec: TeamAgentSpec) -> TeamAgent:
        """Recover a leader while allowing asynchronous member preparation."""
        agent, spec, context, bucket = cls._recovery_inputs(session, team_name, runtime_spec)
        await agent.configure_async(spec, context)
        return cls._finish_recovery(agent, session, team_name, bucket)

    @classmethod
    def _recovery_inputs(
        cls, session: Any, team_name: str, runtime_spec: TeamAgentSpec | None,
    ) -> tuple[TeamAgent, TeamAgentSpec, TeamRuntimeContext, dict]:
        from openjiuwen.agent_teams.runtime.metadata import (
            merge_pending_model_remap,
            read_team_namespace,
        )
        from openjiuwen.core.single_agent.schema.agent_card import AgentCard

        bucket = read_team_namespace(session, team_name)
        if bucket is None:
            raise ValueError(f"No persisted state for team '{team_name}' in session")
        spec_data = bucket.get("spec")
        if spec_data is None:
            raise ValueError(f"No leader spec found for team '{team_name}'")
        spec = TeamAgentSpec.model_validate(spec_data)
        # An explicit host setting also applies when an older team is rebuilt.
        if runtime_spec is not None and "enable_fork" in runtime_spec.model_fields_set:
            spec.enable_fork = runtime_spec.enable_fork
        # build_context is Field(exclude=True) and dropped on the checkpoint
        # round-trip. Prefer the live runtime spec's context on warm recovery;
        # otherwise rebuild it from the serializable seed so provider-based
        # members survive a cold restart. No-op for legacy.
        if runtime_spec is not None and runtime_spec.build_context is not None:
            spec.build_context = runtime_spec.build_context
            # Process-spawn payloads exclude the live context. Keep its seed in
            # sync so recovered members do not reconstruct checkpoint-era policy.
            spec.build_context_seed = copy.deepcopy(runtime_spec.build_context_seed)
        # embedding_config is also Field(exclude=True) — reinject from the
        # live spec so resolve_embedding_config can find it during configure.
        if runtime_spec is not None and runtime_spec.memory and runtime_spec.memory.embedding_config:
            if spec.memory:
                spec.memory.embedding_config = runtime_spec.memory.embedding_config
        spec.materialize_build_context()
        context = TeamRuntimeContext.model_validate(bucket["context"])

        # A checkpoint contains the model pool that was active when the team
        # was first built.  The runtime spec is assembled for the current
        # request, and may carry a newly selected compiler-driven model group.
        # Keep the conversational/session state from the checkpoint, but use
        # the current model selection for all newly configured runtimes.
        # Without this merge a cold recovery silently rebuilt the old
        # by-model-name allocator even though the UI had selected a model
        # group for the current request.
        #
        # Read the leader's model before the merge below replaces it: a leader
        # runs on its allocated model or, without one, on its role's model.
        leader_agent_spec = spec.agents.get(context.role.value) or spec.agents.get("leader")
        checkpoint_model = context.member_model or getattr(leader_agent_spec, "model", None)
        checkpoint_model_name = _model_config_name(checkpoint_model)
        if runtime_spec is not None and runtime_spec.model_pool:
            current_pool = list(runtime_spec.model_pool)
            current_strategy = runtime_spec.model_pool_strategy
            if context.team_spec is None:
                raise ValueError(f"No team spec found for '{team_name}' recovery")
            context.team_spec = context.team_spec.model_copy(
                update={
                    "model_pool": current_pool,
                    "model_pool_strategy": current_strategy,
                }
            )
            # ``TeamAgentSpec.model_pool`` is persisted again at the next
            # lifecycle boundary.  Clear convenience inputs so the snapshot
            # cannot contain two competing model sources.
            spec.model_pool = current_pool
            spec.model_pool_strategy = current_strategy
            spec.model_router = None
            spec.model_intelli_router = None
            # ``ctx.member_model`` takes precedence over the per-agent model in
            # AgentConfigurator. Re-materialize it from the current pool
            # instead of retaining the checkpoint's old client.  Name-routed
            # strategies need an explicit logical name; IntelliRouter always
            # uses its single wildcard entry.
            checkpoint_name = _model_config_name(context.member_model)
            requested_name = requested_session_model_name(runtime_spec)
            # The session's model may have been switched while the team was
            # stopped. The checkpoint then still names the model selected when
            # the team was built; the rebuild follows the requested model.
            allocation_name = requested_name or checkpoint_name
            allocation = None
            resolved_model = None
            if current_strategy == "intelli_router":
                allocation_name = "*"
                spec.leader.model_name = "*"
            elif current_strategy == "by_model_name" and current_pool:
                from openjiuwen.agent_teams.models.allocator import resolve_member_model

                allocation = (
                    resolve_member_model(
                        context.team_spec,
                        model_name=allocation_name,
                        model_index=0,
                    )
                    if allocation_name
                    else None
                )
                if allocation is None:
                    allocation_name = current_pool[0].model_name
                    team_logger.warning(
                        "[{}] checkpoint model {!r} is unavailable; falling back to pool model {!r}",
                        team_name,
                        checkpoint_name,
                        allocation_name,
                    )
                spec.leader.model_name = allocation_name
                resolved_model = resolve_member_model(
                    context.team_spec,
                    model_name=allocation_name,
                    model_index=0,
                )

            if current_strategy == "intelli_router":
                from openjiuwen.agent_teams.models.allocator import build_model_allocator

                allocator = build_model_allocator(spec, context.team_spec)
                allocation = allocator.allocate(allocation_name) if allocator is not None else None
            else:
                from openjiuwen.agent_teams.models.allocator import build_model_allocator

                allocator = build_model_allocator(spec, context.team_spec)
                allocation = allocator.allocate(None) if allocator is not None else None
            context.member_model = (
                allocation.to_team_model_config() if allocation is not None else resolved_model
            )

        # The session's model may have been switched while the team was stopped.
        # The checkpoint then still carries the model selected when the team was
        # built; the rebuilt team follows the model selected for this request.
        requested_model = requested_session_model(runtime_spec)
        # Name and endpoint tell two models apart, as in ``activate`` and
        # ``switch_model``: the same model name on another endpoint is
        # another model.
        requested_identity = session_model_identity(requested_model)
        follows_request = (
            checkpoint_model_name is not None
            and requested_identity is not None
            and requested_identity != session_model_identity(checkpoint_model)
        )
        if follows_request:
            _follow_requested_model(spec, requested_model, checkpoint_model_name)
            context.member_model = requested_model.model_copy(deep=True)
            # Member rows still assigned to the old model are migrated when the
            # leader starts; the marker keeps that step repeatable.
            merge_pending_model_remap(session, team_name, checkpoint_model_name)

        agent_spec = spec.agents.get(context.role.value) or spec.agents["leader"]
        card_id = f"{team_name}_{context.member_name}" if context.member_name else "leader"
        card = agent_spec.card or AgentCard(
            id=card_id,
            name=context.member_name or "leader",
        )
        return cls(card), spec, context, bucket

    @staticmethod
    def _finish_recovery(agent: TeamAgent, session: Any, team_name: str, bucket: dict) -> TeamAgent:
        from openjiuwen.agent_teams.runtime.metadata import read_team_checkpoints

        allocator_state = bucket.get("model_allocator_state")
        if allocator_state:
            agent.restore_allocator_state(allocator_state)
        # Restore named checkpoints so a cold-recovered leader can still
        # resolve ``fork="<checkpoint>"`` for teammates spawned later.
        checkpoints = read_team_checkpoints(session, team_name)
        if checkpoints:
            agent.set_checkpoints_from(checkpoints)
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
        # This is the cold-recovery path: the same session continues, so the
        # leader's conversation -- including the build_team result that carries
        # its collaboration policy -- comes back with it. Mark the backend so
        # build_team refuses a redundant second call (F_76).
        backend = agent.team_backend
        if backend is not None:
            backend.mark_history_restored()
        return agent


def _model_config_name(model: Any) -> str | None:
    """Return the model name selected by a ``TeamModelConfig``-like object."""
    if model is None:
        return None
    for part in ("model_request_config", "model_client_config"):
        name = getattr(getattr(model, part, None), "model_name", None)
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def agent_model(agent: Any) -> Any:
    """Return the model a team agent runs on.

    It is the model its harness was last given, which the agent's next model
    call uses. A runtime that keeps no such model (a third-party one) runs on
    the model allocated to the agent (``runtime_context.member_model``) or,
    when none was allocated, on the model of its role's specification.
    """
    harness = getattr(agent, "harness", None)
    model = getattr(getattr(harness, "agent_spec", None), "model", None)
    if model is None:
        model = getattr(getattr(agent, "runtime_context", None), "member_model", None)
    if model is None:
        # An agent of a team without a model pool runs on the model of its
        # role's specification.
        role = getattr(agent, "role", None)
        agents = getattr(getattr(agent, "spec", None), "agents", None) or {}
        agent_spec = agents.get(role) or agents.get(getattr(role, "value", role))
        model = getattr(agent_spec, "model", None)
    return model


def session_model_identity(model: Any) -> tuple[str, str] | None:
    """Return ``(model name, endpoint)`` of a member model config, or ``None``.

    Tells whether two requests select the same model. The endpoint is empty
    when the config names none.
    """
    if model is None:
        return None
    name = _model_config_name(model)
    if name is None:
        return None
    base = getattr(getattr(model, "model_client_config", None), "api_base", None)
    endpoint = base.strip().rstrip("/") if isinstance(base, str) else ""
    return name, endpoint


def requested_session_model(spec: "TeamAgentSpec | None") -> Any:
    """Return the concrete model a request selects for the leader.

    ``None`` when the request names no single model, for example a model
    group, whose logical name is ``*``. Recovery keeps its existing behaviour
    for such requests.
    """
    if spec is None:
        return None
    leader_spec = (getattr(spec, "agents", None) or {}).get("leader")
    model = getattr(leader_spec, "model", None)
    return None if model is None or _model_config_name(model) == "*" else model


def requested_session_model_name(spec: "TeamAgentSpec | None") -> str | None:
    """Return the name of the model a request selects for the leader."""
    return _model_config_name(requested_session_model(spec))


def _follow_requested_model(
    spec: "TeamAgentSpec",
    requested_model: Any,
    old_name: str,
) -> None:
    """Point every role that followed ``old_name`` at ``requested_model``.

    Members without a model of their own run on their role's spec model, which
    a checkpoint carries from the time the team was built. Roles on any other
    model are left alone.
    """
    for agent_spec in spec.agents.values():
        if agent_spec.model is not None and _model_config_name(agent_spec.model) == old_name:
            agent_spec.model = requested_model.model_copy(deep=True)


__all__ = ["TeamAgent", "team_member_execution_subject", "team_reviewer_execution_subject",
           "agent_model", "requested_session_model", "requested_session_model_name", "session_model_identity"]
