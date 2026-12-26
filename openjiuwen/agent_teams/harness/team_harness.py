# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""TeamHarness: sole adapter between TeamAgent and a NativeHarness brain.

TeamHarness composes a single :class:`NativeHarness` (which IS-A DeepAgent and
drives the full task loop under one supervisor) and exposes the concurrent-safe
interaction surface (``start`` / ``stop`` / ``outputs`` / ``send`` / ``abort`` /
``pause`` / ``subscribe``) plus the team capability hooks the configurator /
coordination need. Replacing DeepAgent with a remote scheduling resource only
requires re-implementing this module; business code in ``agent_teams`` keeps the
same call surface.

Lifecycle: the underlying DeepAgent *configures itself* synchronously in its
constructor so the configurator can read workspace/sys_operation before any run
cycle. ``start(team_session)`` then
binds a child agent session (sharing the team session id, so DeepAgentState
persists) and spins up the supervisor; the same native instance is reused across
run cycles on the same session. A session switch tears the native down and
rebuilds it for the new session; cross-cycle state is recovered from the
persisted session id.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Optional,
)

from openjiuwen.agent_teams._member_io import finish_member_io
from openjiuwen.agent_teams.harness.native_harness import NativeHarness
from openjiuwen.agent_teams.harness.state import HarnessState
from openjiuwen.agent_teams.kv_cache import kv_cache_harness_session_lifecycle_hook
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.run_context import RunContext
from openjiuwen.core.session.agent_team import Session as AgentTeamSession
from openjiuwen.core.session.checkpointer.inmemory import InMemoryCheckpointer
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPTION_KEY,
    ToolInterruptionState,
    match_answers,
    pending_interrupts,
)
from openjiuwen.harness.schema.deep_agent_spec import supports_member_preparation

if TYPE_CHECKING:
    from openjiuwen.agent_teams.schema.build_context import BuildContext
    from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
    from openjiuwen.agent_teams.schema.team import TeamRole
    from openjiuwen.agent_teams.team_context import TaskOutcomeTracker, TaskRevisionTracker
    from openjiuwen.core.single_agent.rail.base import AgentRail
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.goal.schema import GoalStopConfig
    from openjiuwen.harness.schema.config import DeepAgentConfig
    from openjiuwen.harness.schema.deep_agent_spec import TeamModelConfig


@dataclass
class _MemberApprovalCheckpoint:
    """Exact saved checkpoint for a single native in-process member."""

    team_name: str
    member_name: str
    session_id: str
    agent_id: str
    checkpointer: InMemoryCheckpointer
    restore_snapshot: object | None = None
    saved_snapshot: object | None = None
    startup: asyncio.Future[None] | None = None
    exited: bool = False
    ready_written: bool = False

    def current_snapshot(self) -> object | None:
        return self.checkpointer.agent_checkpoint_token(self.session_id, self.agent_id)

    def matches(self, child: Any) -> bool:
        return (
            child.get_session_id() == self.session_id
            and child.checkpoint_agent_id() == self.agent_id
            and child.checkpointer() is self.checkpointer
        )


class TeamHarness:
    """Sole adapter between TeamAgent and a NativeHarness-backed DeepAgent."""

    def __init__(
        self,
        agent_spec: "DeepAgentSpec",
        build_context: "BuildContext | None",
        native: NativeHarness,
        *,
        role: "TeamRole",
        member_name: Optional[str],
        initial_plan_mode: bool = False,
        task_event_tracker: "TaskOutcomeTracker | TaskRevisionTracker | None" = None,
        goal: "GoalStopConfig | None" = None,
        track_completed_turn_fork: bool = False,
    ) -> None:
        self._agent_spec = agent_spec
        # Goal mode, applied to every native this harness builds (a stopped
        # native is terminal, so each run cycle gets a fresh one).
        self._goal = goal
        self._goal_ready: Callable[[], Awaitable[bool]] | None = None
        self._on_goal: Callable[..., Any] | None = None
        self._build_context = build_context
        self._native: Optional[NativeHarness] = native
        self._role = role
        self._member_name = member_name
        self._initial_plan_mode = initial_plan_mode
        self._initial_plan_mode_seeded = False
        # The member's task notice tracker, owned by its TeamAgent (F_129).
        self._task_event_tracker = task_event_tracker
        self._track_completed_turn_fork = track_completed_turn_fork
        self._active_agent_session: Optional[Any] = None
        self._native_session_id: Optional[str] = None
        self._approval_checkpoint: _MemberApprovalCheckpoint | None = None
        self._approval_child = None
        self._bg_controller: Optional[Any] = None
        # Runtime features such as Team Organization mount tools after the
        # harness has been built. Keep those instances so a later native
        # rebuild does not silently lose their LLM-visible abilities.
        self._dynamic_tools: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    @classmethod
    def build(
        cls,
        *,
        agent_spec: "DeepAgentSpec",
        role: "TeamRole",
        member_name: Optional[str],
        initial_plan_mode: bool = False,
        resolved_parts: Any = None,
        build_context: "BuildContext | None" = None,
        task_event_tracker: "TaskOutcomeTracker | TaskRevisionTracker | None" = None,
        goal: "GoalStopConfig | None" = None,
        track_completed_turn_fork: bool = False,
    ) -> "TeamHarness":
        """Construct the native via forward construction and configure it.

        The native materializes itself directly from ``agent_spec`` (no
        throwaway template). The team rails are declared in ``agent_spec.rails``
        (provider-resolved from the build context's extras), so they mount and
        initialize through the spec build + ``ensure_initialized`` path like
        every other rail — no hand-mounting here. The native configures itself
        synchronously in its constructor, so the configurator can read
        ``workspace`` / ``sys_operation`` right after construction.

        Set ``track_completed_turn_fork`` for members that can serve as a fork source.
        """
        native = (
            NativeHarness(agent_spec, build_context) if resolved_parts is None
            else NativeHarness(agent_spec, build_context, resolved_parts=resolved_parts)
        )
        return cls(
            agent_spec,
            build_context,
            native,
            role=role,
            member_name=member_name,
            initial_plan_mode=initial_plan_mode,
            task_event_tracker=task_event_tracker,
            goal=goal,
            track_completed_turn_fork=track_completed_turn_fork,
        )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def build_context(self) -> "BuildContext | None":
        """Return the assembly context this harness was built with."""
        return self._build_context

    # ------------------------------------------------------------------
    # Lifecycle (HarnessProtocol-aligned, one cycle per coordination.start)
    # ------------------------------------------------------------------

    @staticmethod
    async def prepare_visibility_rails(spec: DeepAgentSpec, context: BuildContext) -> dict[int, Any]:
        """Seed member visibility before host discovery, preserving the declared mount order."""
        from openjiuwen.agent_teams.rails.elements import TEAM_SKILL_USE

        prepared = {}
        for index, rail in enumerate(spec.rails or ()):
            if rail.type == TEAM_SKILL_USE:
                prepared[index] = await finish_member_io(asyncio.to_thread(
                    rail.build, language=context.language, workspace=context.workspace, context=context,
                ))
        return prepared

    async def _rebuild_native(self) -> NativeHarness:
        if not supports_member_preparation(self._build_context):
            return NativeHarness(self._agent_spec, self._build_context)
        parts = await self._agent_spec.resolve_parts_async(
            self._build_context, prepare_rails=self.prepare_visibility_rails,
        )
        return NativeHarness(self._agent_spec, self._build_context, resolved_parts=parts)

    async def start(self, *, team_session: Optional[Any] = None) -> None:
        """Bind a child session and start the supervisor for one run cycle.

        The native is torn down at ``stop`` (round-end) and rebuilt here for the
        next cycle because a stopped native is terminal. Cross-cycle state (task
        plan, history, plan mode) recovers from the persisted session id shared
        by the child session.
        """
        if self._native is None or self._native.state is HarnessState.TERMINATED:
            if self._native is not None:
                await self._native.close_team_memory()
            self._native = await self._rebuild_native()
            self._remount_dynamic_tools()
        if self._goal is not None:
            self._native.enable_goal(self._goal, ready=self._goal_ready)
        if self._bg_controller is not None:
            self._native.background_task_controller = self._bg_controller
        self._native.track_completed_turn_fork = self._track_completed_turn_fork
        child = self._make_child_session(team_session)
        kv_cache_harness_session_lifecycle_hook.on_harness_session_created(self, child)
        binding = self._approval_checkpoint
        pending_startup = self.pending_approval_startup()
        snapshot = pending_startup.restore_snapshot if pending_startup is not None else None
        bound_child = binding is not None and isinstance(team_session, AgentTeamSession) and binding.matches(child)
        if snapshot is not None and (not bound_child or binding.current_snapshot() is not snapshot):
            raise RuntimeError("Original member approval checkpoint is unavailable")
        if binding is not None:
            binding.saved_snapshot = None
        await child.pre_run()
        if snapshot is not None:
            interruption = child.get_state(INTERRUPTION_KEY)
            if binding.current_snapshot() is not snapshot or (
                interruption is not None and not isinstance(interruption, ToolInterruptionState)
            ):
                raise RuntimeError("Original member approval checkpoint could not be verified")
        await self._native.start(session=child)
        if self._on_goal is not None:
            await self._native.subscribe(on_goal=self._on_goal)
        self._native_session_id = self._session_id_of(team_session)
        self._active_agent_session = child
        if bound_child:
            self._approval_child = child
        self._seed_initial_plan_mode(child)

    def bind_approval_checkpoint(self, binding: _MemberApprovalCheckpoint) -> None:
        """Bind the member checkpoint before its native harness starts."""
        self._approval_checkpoint = binding

    def pending_approval_startup(self) -> _MemberApprovalCheckpoint | None:
        """Return the checkpoint binding while approval recovery is starting."""
        binding = self._approval_checkpoint
        if binding is not None and binding.startup is not None and not binding.startup.done():
            return binding
        return None

    def confirm_approval_startup(self) -> None:
        """Signal that the restored member owns the claim and can read its mail."""
        binding = self.pending_approval_startup()
        if binding is not None:
            binding.startup.set_result(None)

    async def stop(self) -> None:
        """Stop the native supervisor; keep the (terminated) native for config reads.

        The terminated native still answers ``workspace`` / ``sys_operation`` /
        ``deep_config``; :meth:`start` rebuilds a fresh one next cycle. Owned
        swarmflow runs are left running: they are hosted by the member runtime
        and the team-level controller, not by this cycle's native, so the
        round recycle must not stop them (only :meth:`dispose` does, for
        permanent teardown).
        """
        native = self._native
        child = self._active_agent_session
        binding = None
        if child is not None and native is not None and child is self._approval_child:
            if native.state is HarnessState.IDLE and native.active_round is None:
                binding = self._approval_checkpoint
        if native is not None and native.state is not HarnessState.TERMINATED:
            await native.stop()
        try:
            if self._active_agent_session is not None:
                child = self._active_agent_session
                before = binding.current_snapshot() if binding is not None else None
                await child.commit()
                if binding is not None:
                    saved = binding.current_snapshot()
                    if saved is not before:
                        binding.saved_snapshot = saved
        except Exception:
            logger.debug(
                "[TeamHarness] commit raised during teardown, ignoring",
                exc_info=True,
            )
        finally:
            self._native_session_id = None
            self._active_agent_session = None
            self._approval_child = None

    async def run_once(self, content: Any, *, team_session: Optional[Any] = None) -> dict[str, Any]:
        """Run one non-streaming execution; returns the ``Runner.run_agent`` dict.

        Single-shot counterpart to the streaming ``start`` / ``send`` / ``outputs``
        cycle: builds (or reuses) the native, binds a child session, and runs one
        ``NativeHarness.run_once`` (DeepAgent invoke — task loop preserved, no
        supervisor / steer). Used by swarmflow workers so each worker is a
        teammate-equivalent harness driven for exactly one execution.

        Args:
            content: The query for this execution.
            team_session: Optional team session to derive the child session from;
                when omitted a standalone child session is created.

        Returns:
            The invoke result dict (same shape as ``Runner.run_agent``).
        """
        if self._native is None or self._native.state is HarnessState.TERMINATED:
            if self._native is not None:
                await self._native.close_team_memory()
            self._native = await self._rebuild_native()
            self._remount_dynamic_tools()
            # Unlike ``start`` (:meth:`start` re-pushes ``_bg_controller`` onto
            # the rebuilt native), run_once callers (workers, scheduler,
            # tiny_agent) never hold a background task controller, so no
            # re-push happens here. A future controller-holding run_once
            # caller must add it.
        child = self._make_child_session(team_session)
        kv_cache_harness_session_lifecycle_hook.on_harness_session_created(self, child)
        await child.pre_run()
        self._active_agent_session = child
        try:
            return await self._native.run_once(content, session=child)
        finally:
            try:
                await child.post_run()
            except Exception:
                logger.debug("[TeamHarness] post_run raised during teardown, ignoring", exc_info=True)
            finally:
                try:
                    await kv_cache_harness_session_lifecycle_hook.after_harness_session_finished(self, child)
                except Exception:
                    logger.debug(
                        "[TeamHarness] session-finished hook raised during teardown, ignoring",
                        exc_info=True,
                    )
                finally:
                    self._active_agent_session = None

    async def dispose(self) -> None:
        """Permanently destroy the native and release its process-global resources.

        Called on permanent teardown (coordination stop / session discard /
        member shutdown), not on round-end :meth:`stop`: it stops the native
        (idempotent) and drops its ``sys_operation`` so a discarded
        member/session does not leak it. No-op when no native was ever built.
        """
        await self._stop_owned_swarmflow_runs(include_paused=True)
        if self._active_agent_session is not None:
            await self._active_agent_session.commit()
        if self._native is not None:
            await self._native.dispose()

    async def _stop_owned_swarmflow_runs(self, *, include_paused: bool = False) -> None:
        """Gracefully stop this member's swarmflow runs before harness teardown.

        The native's ``stop`` cancels in-flight async tools as a bare cancel:
        the swarmflow task dies with no terminal progress event and no journal
        record, leaving the embedder's workflow card stuck on running. Stopping
        through the controller first unwinds each run properly (abort →
        terminal event → journal record). Best-effort: a controller failure
        only logs — teardown must proceed regardless. No controller attached
        (teammates today, leader-less embedders) or no member name: no-op.
        """
        controller = self._bg_controller
        if controller is None or not self._member_name:
            return
        try:
            await controller.stop_by_owner(self._member_name, include_paused=include_paused)
        except Exception:
            logger.warning(
                "[TeamHarness] stop_by_owner failed for member %s; continuing teardown",
                self._member_name,
                exc_info=True,
            )

    @staticmethod
    def _session_id_of(team_session: Optional[Any]) -> Optional[str]:
        """Extract the session id from a team session, or None."""
        if team_session is not None and hasattr(team_session, "get_session_id"):
            return team_session.get_session_id()
        return None

    def _make_child_session(self, team_session: Optional[Any]) -> Any:
        """Create the child agent session the native runs on for this cycle.

        Derives from the team session (sharing its id, so DeepAgentState
        persists) when available; otherwise creates a standalone session.
        """
        card = self._native.card if self._native is not None else None
        binding = self._approval_checkpoint
        if binding is not None and isinstance(team_session, AgentTeamSession) and card is not None:
            if team_session.get_session_id() == binding.session_id and card.id == binding.agent_id:
                return team_session.create_agent_session(
                    card=card,
                    share_stream_writer=False,
                    member_name=self._member_name,
                    _checkpointer=binding.checkpointer,
                )
        if team_session is not None and hasattr(team_session, "create_agent_session"):
            return team_session.create_agent_session(
                card=card,
                share_stream_writer=False,
                member_name=self._member_name,
            )
        from openjiuwen.core.session.agent import create_agent_session

        return create_agent_session(card=card)

    async def announce_task_revisions(self) -> None:
        """Deliver the member's pending task edit notice now, if it has one (F_129).

        The member's task notice tracker (its TeamAgent's, the same instance
        the policy rail borrows) is the only source of the notice. Outside a
        run cycle there is no session to claim against, so nothing is claimed:
        the rail tells the member on its next input. The notice steers a busy
        member and starts a round for an idle one.
        """
        tracker = self._task_event_tracker
        session = self.current_session()
        if tracker is None or session is None:
            return
        await tracker.announce(session, lambda text: self.send(text, immediate=True))

    def current_session(self) -> Any | None:
        """Return the active child Session, if this harness is running."""
        return self._active_agent_session

    def _seed_initial_plan_mode(self, session: Any) -> None:
        """Seed the leader into plan mode on the first cycle when configured."""
        if not self._is_initial_team_plan_leader():
            return
        if self._initial_plan_mode_seeded or self._native is None:
            return
        state = self._native.load_state(session)
        if state.plan_mode.mode != "plan":
            self._native.switch_mode(session, "plan")
        self._initial_plan_mode_seeded = True

    def _is_initial_team_plan_leader(self) -> bool:
        return self._initial_plan_mode and getattr(self._role, "value", self._role) == "leader"

    # ------------------------------------------------------------------
    # Interaction surface (forwarded to the native)
    # ------------------------------------------------------------------

    def get_deep_agent(self):
        """Return the underlying ``DeepAgent`` (``NativeHarness``)."""
        return self._native

    @property
    def state(self) -> HarnessState:
        """Return the native's lifecycle phase, or IDLE when no cycle is live."""
        return self._native.state if self._native is not None else HarnessState.IDLE

    @property
    def session_id(self) -> Optional[str]:
        """Return the native's session id, or None when no cycle is live."""
        return self._native.session_id if self._native is not None else None

    def outputs(self) -> AsyncIterator[Any]:
        """Return the native's output chunk iterator for the current cycle."""
        if self._native is None:
            raise_error(
                StatusCode.AGENT_TEAM_EXECUTION_ERROR,
                error_msg="TeamHarness.outputs() before start().",
            )
        return self._native.outputs()

    def active_input_snapshot(self) -> tuple[object, str] | None:
        """Return the active native round identity and a bounded text excerpt."""
        active = self._native.active_round if self._native is not None else None
        if active is None:
            return None
        query = active.original_query
        text = query if isinstance(query, str) else ""
        return active, text[-1500:]

    async def send(
        self,
        content: Any,
        *,
        immediate: bool = False,
        run_context: RunContext | None = None,
    ) -> Any:
        """Submit input to the native; ``immediate`` steers the active round."""
        if self._native is None:
            raise_error(
                StatusCode.AGENT_TEAM_EXECUTION_ERROR,
                error_msg="TeamHarness.send() before start().",
            )
        if run_context is None:
            return await self._native.send(content, immediate=immediate)
        return await self._native.send(
            content,
            immediate=immediate,
            run_context=run_context,
        )

    @property
    def agent_spec(self) -> "DeepAgentSpec":
        """The spec the current native was built from, and the next one will be."""
        return self._agent_spec

    def replace_model(
        self,
        model: "TeamModelConfig",
        *,
        kv_cache_affinity_config: Any = None,
        client: Any = None,
    ) -> None:
        """Run this member on ``model`` from its next round on.

        The spec is updated first, so a native rebuilt later follows the new
        model as well. No round may be running. ``client`` is a model client
        already built from ``model``.
        """
        self._agent_spec = self._agent_spec.model_copy(update={"model": model})
        if self._native is not None:
            self._native.replace_model(
                model, kv_cache_affinity_config=kv_cache_affinity_config, client=client
            )

    def leader_stop(self) -> dict | None:
        return self._native.leader_stop() if self._native is not None else None

    def set_leader_stop(self, marker: dict | None) -> None:
        if self._native is not None:
            self._native.set_leader_stop(marker)

    async def resume_interrupt(
        self, content: Any, *, run_context: RunContext | None = None,
    ) -> Any:
        """Forward Team-directed answers without falling back to ordinary send."""
        if self._native is None:
            raise_error(
                StatusCode.AGENT_TEAM_EXECUTION_ERROR,
                error_msg="TeamHarness interrupt resume before start().",
            )
        return await self._native.resume_interrupt(content, run_context=run_context)

    async def abort(self, *, immediate: bool = False) -> None:
        """Abort the active round: graceful (False) or hard+rollback (True).

        A no-op when no run cycle is live (the native was never started, or was
        already stopped): teardown paths (``drain_agent_task`` → ``cancel_agent``)
        reach here even when coordination started session-less, and the native
        rejects abort before ``start``.
        """
        if self._is_cycle_active():
            await self._native.abort(immediate=immediate)

    async def pause(self) -> None:
        """Pause the active round at its nearest inner iteration boundary.

        The round stays resumable in place (see :meth:`resume`). A no-op when no
        run cycle is live.
        """
        if self._is_cycle_active():
            await self._native.pause()

    async def resume(
        self,
        *,
        query: str | None = None,
        replay_query: bool = False,
    ) -> None:
        """Continue a paused round in place, from its preserved context.

        A no-op when no run cycle is live. ``query`` drives a cold resume after
        the native was rebuilt (see :meth:`NativeHarness.resume`).
        """
        if self._is_cycle_active():
            await self._native.resume(query=query, replay_query=replay_query)

    @property
    def paused_query(self) -> Optional[str]:
        """The paused round's originating query, or None when not paused."""
        if self._native is None:
            return None
        return self._native.paused_query

    @property
    def paused_needs_query_replay(self) -> bool:
        """Whether resuming the paused round must re-append ``paused_query``."""
        if self._native is None:
            return False
        return self._native.paused_needs_query_replay

    def _is_cycle_active(self) -> bool:
        """Return whether a run cycle is live (native started, not yet stopped).

        ``_active_agent_session`` is bound in :meth:`start` and cleared in
        :meth:`stop`, so it is the single signal distinguishing a started native
        (which accepts abort/pause) from one that was never started or already
        torn down (which would raise in ``_require_alive``).
        """
        return self._native is not None and self._active_agent_session is not None

    async def subscribe(
        self,
        *,
        on_state: Callable[..., Any] | None = None,
        on_round: Callable[..., Any] | None = None,
    ) -> None:
        """Register phase/round callbacks on the native (no-op before start)."""
        if self._native is not None:
            await self._native.subscribe(on_state=on_state, on_round=on_round)

    # ------------------------------------------------------------------
    # Goal mode
    # ------------------------------------------------------------------

    @property
    def goal_enabled(self) -> bool:
        """Whether this harness was built with goal mode on."""
        return self._goal is not None

    @property
    def goal_manager(self) -> Any | None:
        """The running native's goal manager; None when goal mode is off or not started."""
        return self._native.goal_manager if self._native is not None else None

    @property
    def goal_session(self) -> Any | None:
        """The session the running native keeps its goal on; None before start."""
        return self._native.session if self._native is not None else None

    def set_goal_hooks(
        self,
        *,
        ready: Callable[[], Awaitable[bool]] | None = None,
        on_goal: Callable[..., Any] | None = None,
    ) -> None:
        """Install the team's goal hooks; they apply from the next ``start``.

        Args:
            ready: Precondition a goal attempt waits for (the leader waits for
                the team to go quiet). None lets an attempt start whenever
                the member would otherwise go idle.
            on_goal: Called with ``goal`` (the record as a dict, or None once
                cleared) whenever the goal record changes.
        """
        self._goal_ready = ready
        self._on_goal = on_goal

    def nudge_goal(self) -> None:
        """Ask the native to re-check whether a goal attempt should start."""
        if self._native is not None and self._native.state is not HarnessState.TERMINATED:
            self._native.nudge_goal()

    # ------------------------------------------------------------------
    # Interrupt-resume helpers
    # ------------------------------------------------------------------

    def has_pending_interrupt(self) -> bool:
        """Return True if the agent has an interruption state to resume."""
        session = self._interrupt_session()
        if session is None:
            return False
        return session.get_state(INTERRUPTION_KEY) is not None

    def is_pending_interrupt_resume_valid(self, user_input: Any) -> bool:
        """Return True if ``user_input`` matches the pending interrupt requests."""
        if not isinstance(user_input, InteractiveInput):
            return False
        session = self._interrupt_session()
        if session is None:
            return False
        # Every answer must address a pending request, including a lone permission.
        pending = pending_interrupts(session.get_state(INTERRUPTION_KEY))
        matched = match_answers(user_input, pending)
        return bool(matched.answers) and not matched.unmatched

    def _interrupt_session(self) -> Optional[Any]:
        if self._native is None:
            return None
        return self._native.loop_session or self._active_agent_session

    def init_cwd_for_round(self) -> None:
        """Initialize the per-round cwd from the workspace root."""
        workspace = self.workspace
        if workspace is None:
            return
        from openjiuwen.core.sys_operation.cwd import init_cwd

        init_root = workspace.root_path
        init_cwd(init_root, workspace=init_root)

    # ------------------------------------------------------------------
    # Config snapshots (read off the configured native's deep_config)
    # ------------------------------------------------------------------

    @property
    def deep_config(self) -> Optional["DeepAgentConfig"]:
        """Return the live DeepAgentConfig snapshot."""
        return self._native.deep_config if self._native is not None else None

    @property
    def workspace(self) -> Optional[Any]:
        """Return the workspace bound to the underlying agent, if any."""
        config = self.deep_config
        return config.workspace if config is not None else None

    @property
    def sys_operation(self) -> Optional[Any]:
        """Return the sys_operation bound to the underlying agent."""
        config = self.deep_config
        return config.sys_operation if config is not None else None

    @property
    def model(self) -> Any:
        """Return the model used by the underlying agent."""
        config = self.deep_config
        return config.model if config is not None else None

    # ------------------------------------------------------------------
    # Rail / tool registration (forwarded to the native)
    # ------------------------------------------------------------------

    def find_rails(self, rail_type: type) -> list["AgentRail"]:
        """Return rails of ``rail_type`` mounted on the underlying agent."""
        if self._native is None:
            return []
        return self._native.find_rails_by_type((rail_type,))

    async def register_rail(self, rail: "AgentRail") -> None:
        """Register an additional rail on the running agent."""
        if self._native is not None:
            await self._native.register_rail(rail)

    async def unregister_rail(self, rail: "AgentRail") -> None:
        """Unregister a previously registered rail."""
        if self._native is not None:
            await self._native.unregister_rail(rail)

    def add_tool(self, tool: Any) -> None:
        """Register one extra tool instance on the running native (idempotent per id).

        Used for per-turn tools a long-lived session needs transiently — e.g. the
        ``structured_output`` tool an ``agent_session`` turn mounts only while a
        schema is requested. The ability manager re-qualifies the id per owner, so
        concurrent sessions never collide; pair with :meth:`remove_tool` at turn end.
        """
        tool_name = getattr(getattr(tool, "card", None), "name", None)
        if not tool_name:
            raise ValueError("dynamically registered tools must define card.name")
        self._dynamic_tools[tool_name] = tool
        self._mount_dynamic_tool(tool)

    def remove_tool(self, name: str) -> None:
        """Drop a previously :meth:`add_tool`-ed tool by its (unqualified) name."""
        self._dynamic_tools.pop(name, None)
        if self._native is not None:
            self._native.ability_manager.remove_ability(name)

    def _remount_dynamic_tools(self) -> None:
        """Restore tools mounted after construction onto a rebuilt native."""

        for tool in self._dynamic_tools.values():
            self._mount_dynamic_tool(tool)

    def _mount_dynamic_tool(self, tool: Any) -> None:
        if self._native is not None:
            self._native.ability_manager.add_ability(tool.card, tool)

    def add_rail(self, rail: Any) -> None:
        """Queue an extra rail on the native brain (registered on next invoke/start).

        Mirrors :meth:`add_tool` for behavioural constraints — e.g. swarmflow
        mounts a rail that force-finishes a round once ``structured_output`` is
        captured. Must be called before the round/turn that should honour it
        (queued into the native's pending rails, registered at init).
        """
        if self._native is not None:
            self._native.add_rail(rail)

    def register_member_tools(self, memory_manager: Any) -> None:
        """Register the team memory toolkit on the underlying agent."""
        if self._native is not None:
            memory_manager.register_tools(self._native)

    async def inject_member_memory(self, memory_manager: Any, query: str) -> None:
        """Inject loaded memory into the agent's system prompt."""
        if self._native is not None:
            await memory_manager.load_and_inject(self._native, query=query)

    @property
    def background_task_controller(self) -> Optional[Any]:
        """Return the embedder's attached background task controller, or None.

        Read side of :meth:`set_background_task_controller`: the session-level
        controller the embedder attached (None before attach / for embedders
        that hold none). The spawn path reads it off the leader to hand the
        SAME instance to an in-process teammate, so every member's runs
        register in one session registry.
        """
        return self._bg_controller

    def set_background_task_controller(self, controller: Any) -> None:
        """Attach the embedder's background task controller (pause/resume surface).

        Stored on the adapter so it survives native rebuilds across run cycles
        (``start`` re-pushes it to the freshly built native); also pushed to the
        current native immediately so a controller attached after start takes
        effect without waiting for the next cycle.
        """
        self._bg_controller = controller
        if self._native is not None:
            self._native.background_task_controller = controller

    # ------------------------------------------------------------------
    # Internal access
    # ------------------------------------------------------------------

    @property
    def inner_agent(self) -> Optional["DeepAgent"]:
        """Return the underlying NativeHarness (a DeepAgent).

        Production code MUST NOT use this. It exists for tests and a few narrow
        migration helpers. Reach-throughs should be tracked and removed.
        """
        return self._native


__all__ = ["TeamHarness"]
