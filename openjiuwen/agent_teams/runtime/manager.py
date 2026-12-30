# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Runner-scoped owner of the active TeamAgent runtime pool.

Holds the in-process ``TeamRuntimePool`` and dispatches each
``run_agent_team_streaming`` call to one of the four recovery paths
exposed by ``agent_teams.factory`` (or rejects the call when the pool /
checkpoint state forbids it). Pool entries are the sole source of truth
for "which teams are currently active"; the manager itself holds no
parallel ``_active_*`` mirror.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Optional,
)

from openjiuwen.agent_teams.context import (
    reset_session_id,
    set_session_id,
)
from openjiuwen.agent_teams.interaction import (
    DeliverResult,
    ExternalTeamEvent,
    GodViewMessage,
    HumanAgentInbox,
    HumanAgentMessage,
    HumanAgentNotEnabledError,
    InteractPayload,
    OperatorMessage,
    UnknownHumanAgentError,
    UserInbox,
)
from openjiuwen.agent_teams.interaction.router import (
    parse_interact_str,
    resolve_targets,
)
from openjiuwen.agent_teams.monitor import (
    TeamMonitor,
    create_monitor,
)
from openjiuwen.agent_teams.paths import team_home, team_workspace_dir
from openjiuwen.agent_teams.runtime.dispatch import (
    RunAction,
    RunActionKind,
    decide_run_action,
)
from openjiuwen.agent_teams.runtime.metadata import (
    read_team_db_state,
    read_team_names_in_session,
    read_team_namespace,
    read_teams_bucket,
)
from openjiuwen.agent_teams.runtime.pool import (
    ActiveTeam,
    ActiveTeamInfo,
    RuntimeState,
    TeamRuntimePool,
)
from openjiuwen.agent_teams.kv_cache import kv_cache_hooks
from openjiuwen.agent_teams.schema.status import MemberStatus
from openjiuwen.agent_teams.team_workspace.access import remove_team_workspace_alias
from openjiuwen.agent_teams.tools.database import DatabaseConfig
from openjiuwen.agent_teams.worktree.session_cleanup import remove_session_worktrees
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.session.agent_team import (
    Session as AgentTeamSession,
)
from openjiuwen.core.session.agent_team import (
    create_agent_team_session,
)
from openjiuwen.core.session.checkpointer import CheckpointerFactory
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput

if TYPE_CHECKING:
    from openjiuwen.core.events.protocol import ExtensionEventBusProtocol
    from openjiuwen.agent_teams.extensions.monitor_event_bridge import TeamMonitorEventBridge
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec


@dataclass(slots=True)
class TeamRuntimeActivation:
    """Resolved team runtime and the action that produced it."""

    agent: Optional["TeamAgent"]
    session: AgentTeamSession
    action: RunAction


@dataclass(slots=True)
class TeamSessionReleaseInfo:
    """Resolved session-scoped release info for one or more persisted teams."""

    team_names: list[str]
    db_config: DatabaseConfig


# Per-member abort timeout for reset_session's in-flight round teardown.
# abort() is a put + await ack with no internal timeout; a member supervisor
# wedged in a non-cancellable await would otherwise hang the whole reset.
_RESET_ABORT_TIMEOUT_SECONDS: float = 5.0
_TEAM_STOP_TIMEOUT_SECONDS: float = 10.0


async def _clear_inprocess_members_inflight(entry: "ActiveTeam") -> None:
    """Abort each in-process member's in-flight round before ``stop_team``.

    ``force_kill`` (the stop-team teardown path) is a bare ``task.cancel`` that
    bypasses ``harness.abort``, so without an explicit abort the interrupted
    round's incomplete ``tool_call`` would survive in the member's checkpoint
    and be restored by COLD_RECOVER ``pre_run`` -> the member resumes the old
    task instead of the leader's new dispatch. This runs
    ``stream_controller.cancel_agent`` (``= harness.abort(immediate=True)``)
    per in-process member before the ``stop_team`` fallback. The abort drives
    ``ReActAgent``'s ``CancelledError`` path -> ``_cleanup_context_on_cancel``,
    which drops the incomplete tool debris (so the member does not re-execute
    it) while keeping the UserMessage + completed tool pairs + history, then
    ``_save_contexts_on_cancel`` persists that sanitized state.

    Only in-process members expose ``agent_ref`` (the member TeamAgent);
    subprocess members (``SpawnedProcessHandle`` without ``agent_ref``) are
    skipped — cross-process abort is a separate workstream. Best-effort:
    per-member failures are logged and do not abort the reset (the
    ``stop_team``/``force_kill`` fallback still runs afterward).
    """
    spawn_mgr = getattr(getattr(entry, "agent", None), "spawn_manager", None)
    handles = getattr(spawn_mgr, "spawned_handles", None) or {}
    if not handles:
        return
    abort_t0 = time.perf_counter()
    for member_name, handle in list(handles.items()):
        agent_ref = getattr(handle, "agent_ref", None)
        if agent_ref is None:
            team_logger.warning(
                "reset_session: member {} has no agent_ref (subprocess?), skip in-flight clear",
                member_name,
            )
            continue
        stream_controller = getattr(agent_ref, "stream_controller", None)
        if stream_controller is None:
            team_logger.warning(
                "reset_session: member {} has no stream_controller, skip in-flight clear",
                member_name,
            )
            continue
        # Do NOT catch asyncio.CancelledError here: a cancel escaping
        # wait_for means the outer reset task itself was cancelled (a
        # timeout raises TimeoutError, caught below). Swallowing it would
        # keep reset running stop_team / task-board clear / checkpoint
        # mutation after the caller already aborted -- breaking cancel
        # semantics. Let it propagate.
        try:
            await asyncio.wait_for(
                stream_controller.cancel_agent(),
                timeout=_RESET_ABORT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            team_logger.warning(
                "reset_session: member {} abort timed out after {}s",
                member_name,
                _RESET_ABORT_TIMEOUT_SECONDS,
            )
        except Exception as e:  # noqa: BLE001 - best-effort, keep resetting other members
            team_logger.warning(
                "reset_session: member {} abort failed: {}",
                member_name,
                e,
            )
    team_logger.info(
        "lifecycle_timing reset reset_member_abort duration_ms={:.0f}",
        (time.perf_counter() - abort_t0) * 1000,
    )


def _live_team_session(entry: "ActiveTeam"):
    """Best-effort: the live ``AgentTeamSession`` bound to ``entry``, or None.

    Tolerates agents without ``session_manager`` (subprocess members, test
    mocks): returns None so callers skip the live-clear and fall back to the
    throwaway clear. In production every pooled leader is a ``TeamAgent`` with
    ``session_manager`` (team_agent.py:272-274), so this returns the live
    session there. Any access error is swallowed to None (best-effort).
    """
    session_mgr = getattr(getattr(entry, "agent", None), "session_manager", None)
    if not callable(session_mgr):
        return None
    try:
        return getattr(session_mgr(), "team_session", None)
    except Exception:  # noqa: BLE001 - best-effort; throwaway clear is the fallback
        return None


class TeamRuntimeManager:
    """Owns the in-process ``TeamRuntimePool`` and runs the dispatch + side-effect cycle."""

    def __init__(self) -> None:
        self._pool: TeamRuntimePool = TeamRuntimePool()
        self._extension_bus: ExtensionEventBusProtocol | None = None

    @property
    def extension_bus(self) -> "ExtensionEventBusProtocol | None":
        """The host-initialized extension bus injected for this Runner, if any.

        None means no extension wiring: teams then run with the default
        business behavior and no monitor-event bridge is mounted.
        """
        return self._extension_bus

    def set_extension_bus(self, bus: "ExtensionEventBusProtocol | None") -> None:
        """Inject the host-initialized extension bus (before first activate).

        The bus must already have run ``ops.build`` — the team side only
        triggers events and never registers on it. Passing None drops the
        wiring; entries activated afterwards mount no bridge.

        Args:
            bus: A host-initialized bus, or None to unwire.
        """
        self._extension_bus = bus

    async def _start_monitor_event_bridge(
        self,
        agent: "TeamAgent",
        team_name: str,
        session_id: str,
    ) -> "TeamMonitorEventBridge | None":
        """Mount the extension monitor-event bridge for a freshly built entry.

        No bus wiring means no bridge and no listener — the zero-overhead
        no-extension path. The listener registers before the consumer task
        starts so no enqueued notification waits for a task that is not yet
        draining.

        Lazy imports: the extensions package pulls the prompts chain, which
        the rest of manager.py keeps out of import time (same convention as
        the TeamAgent import below).
        """
        bus = self._extension_bus
        if bus is None:
            return None
        from openjiuwen.agent_teams.extensions.events import build_monitor_event_dispatcher
        from openjiuwen.agent_teams.extensions.monitor_event_bridge import TeamMonitorEventBridge

        async def dispatch(event, event_session_id: str) -> None:
            # Teams can outlive a host extension restart. Resolve the current
            # bus at delivery so this listener never owns a retired registry.
            current = self._extension_bus
            if current is not None:
                await build_monitor_event_dispatcher(current)(event, event_session_id)

        bridge = TeamMonitorEventBridge(
            team_name=team_name,
            session_id=session_id,
            dispatcher=dispatch,
        )
        agent.add_event_listener(bridge.on_internal_event)
        await bridge.start()
        return bridge

    @staticmethod
    async def _stop_monitor_event_bridge(entry: ActiveTeam) -> None:
        """Dismount the entry's bridge: stop accepting, drain nothing, detach.

        Stop order: the bridge stops accepting and its consumer exits
        (unprocessed notifications count as dropped, never replayed), then
        the listener detaches so the soon-to-be-torn-down coordination loop
        no longer delivers into a closed bridge. A pause keeps the bridge —
        only the stop paths call this.
        """
        bridge = entry.monitor_event_bridge
        if bridge is None:
            return
        entry.monitor_event_bridge = None
        await bridge.stop()
        entry.agent.remove_event_listener(bridge.on_internal_event)


    @property
    def pool(self) -> TeamRuntimePool:
        """Process-local TeamRuntimePool tracking active team runtimes."""
        return self._pool

    async def activate(
        self,
        spec: "TeamAgentSpec",
        session: str | AgentTeamSession | None,
        inputs: object = None,
    ) -> TeamRuntimeActivation:
        """Resolve the TeamAgent to run for the target team/session."""
        team_session = TeamRuntimeManager._build_session(session)
        target_session_id = team_session.get_session_id()
        team_name = spec.team_name

        pool_entry = await self._pool.get(team_name)
        if pool_entry is not None and pool_entry.state is RuntimeState.STOPPING:
            raise_error(StatusCode.AGENT_TEAM_BUSY_INVALID, team_name=team_name,
                        session_id=pool_entry.current_session_id, reason="team runtime is still stopping")
        # Session switch policy: any pool entry on a different session is
        # torn down before dispatch. This collapses the old WARM_RECOVER /
        # NEW_TEAM_IN_SESSION_WARM paths (which reused the same TeamAgent
        # across sessions) into stop+remove+cold-rebuild, so every
        # cross-session run starts from a freshly built agent on the new
        # session and stale contextvars / state cannot leak across.
        if pool_entry is not None and pool_entry.current_session_id != target_session_id:
            team_logger.info(
                "activate: stale pool entry for team {} on session {}; stop+remove before rebuilding on session {}",
                team_name,
                pool_entry.current_session_id,
                target_session_id,
            )
            await self.stop_team(
                team_name=team_name,
                session_id=pool_entry.current_session_id,
            )
            pool_entry = None
        team_in_session, team_in_db, team_db_state = await self._inspect_session(
            spec,
            team_session,
            team_name,
        )
        await self._check_activation_entry(team_name, pool_entry)
        action = decide_run_action(
            team_in_db=team_in_db,
            team_in_session=team_in_session,
            pool_entry=pool_entry,
            target_session_id=target_session_id,
            target_team_name=team_name,
            team_db_state=team_db_state,
        )
        team_logger.info(
            "activate: team {} session {} dispatched to {} (in_db={}, in_session={}, db_state={}, pooled={})",
            team_name,
            target_session_id,
            action.kind.value,
            team_in_db,
            team_in_session,
            team_db_state,
            pool_entry is not None,
        )
        return await self._apply_action(
            action,
            spec=spec,
            team_session=team_session,
            pool_entry=pool_entry,
            inputs=inputs,
        )

    async def finalize(
        self,
        *,
        team_name: str,
        session_id: str,
    ) -> None:
        """Settle a leader run cycle: choose pause vs stop, sync pool entry.

        Called from the Runner's stream/invoke finally for the leader path.
        Owns the pause-vs-stop decision so ``CoordinationKernel.finalize_round``
        can stay a pure round-end cleanup hook and external ``stop_team``
        calls cannot be silently overridden by a finally-time re-pause.

        Decision rule:
          - shutdown_requested (teammate explicitly asked to leave) → stop
          - ``agent.lifecycle != "persistent"`` → stop
          - otherwise → pause

        Idempotent: when the pool entry is already gone (an external
        ``stop_team`` ran first), this is a no-op. Re-entry against an
        already-stopped/paused kernel is also safe thanks to the lifecycle
        state-machine guards in :class:`CoordinationKernel`.
        """
        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None:
            team_logger.debug(
                "finalize: no pool entry for team {} session {}; nothing to settle",
                team_name,
                session_id,
            )
            return
        if entry.state is RuntimeState.STOPPING:
            return  # The explicit stop owns teardown; never re-pause its runtime.
        agent = entry.agent
        finalize_t0 = time.perf_counter()
        try:
            shutdown_requested = await agent.is_shutdown_requested()
            if entry.state is RuntimeState.STOPPING:
                return
            if shutdown_requested or agent.lifecycle != "persistent":
                team_logger.info(
                    "finalize: stopping team {} session {} (shutdown_requested={}, lifecycle={})",
                    team_name,
                    session_id,
                    shutdown_requested,
                    agent.lifecycle,
                )
                await self.stop_team(team_name=team_name, session_id=session_id)
            else:
                team_logger.info(
                    "finalize: pausing persistent team {} session {}",
                    team_name,
                    session_id,
                )
                await self._pause_entry(entry)
        except Exception as exc:
            team_logger.warning(
                "Failed to finalize team {} on session {}: {}",
                team_name,
                session_id,
                exc,
            )
        finally:
            team_logger.info(
                "[{}] lifecycle_timing finalize finalize_total duration_ms={:.0f}",
                team_name,
                (time.perf_counter() - finalize_t0) * 1000,
            )

    # team_member statuses that already encode a finalize-side outcome
    # written by some other party (leader stop/pause marks or shutdown_self).
    # Manager.finalize_member must not overwrite these because doing so would
    # silently undo ``shutdown_self``'s SHUTDOWN write or the leader's
    # STOPPED/PAUSED marks set just before tearing down the in-process task.
    _MEMBER_FINALIZED_STATUSES = frozenset(
        {
            MemberStatus.STOPPED,
            MemberStatus.PAUSED,
            MemberStatus.SHUTDOWN,
        }
    )

    @staticmethod
    async def finalize_member(agent: "TeamAgent") -> None:
        """Settle a non-leader run cycle (teammate / human-agent).

        Spawned teammates do not enter the pool; the run cycle still has
        to consume a pending shutdown request or pause the kernel for the
        next assignment.

        Persisted ``team_member`` status is owned here for the natural
        round-end path:
          - SHUTDOWN_REQUESTED -> stop + mark SHUTDOWN.
          - otherwise -> pause + mark READY (next assignment can pick it up).

        When ``team_member`` is already in
        :data:`_MEMBER_FINALIZED_STATUSES` someone else has written the
        outcome (leader's ``_mark_live_teammates`` or ``shutdown_self``),
        so we only tear down the kernel and skip the status write entirely.
        """
        member = agent.team_member
        member_name = getattr(agent, "member_name", "?")
        try:
            current_status: Optional[MemberStatus] = None
            if member is not None:
                try:
                    current_status = await member.status()
                except Exception as exc:
                    team_logger.debug(
                        "Failed to read team_member status during finalize_member: {}",
                        exc,
                    )
            already_finalized = (
                current_status is not None and current_status in TeamRuntimeManager._MEMBER_FINALIZED_STATUSES
            )

            async def _evict_member() -> None:
                await kv_cache_hooks.evict_member(agent, reason="member-shutdown")

            if already_finalized:
                # External party (leader stop/pause, shutdown_self) already
                # wrote a terminal/quiescent status. Just close the kernel.
                team_logger.info(
                    "finalize_member: team member {} already finalized (status={}); closing kernel only",
                    member_name,
                    current_status.value if current_status is not None else None,
                )
                if (
                    current_status is MemberStatus.SHUTDOWN
                    and await kv_cache_hooks.has_manageable_member_binding(agent)
                ):
                    await agent.stop_coordination(on_quiesced=_evict_member)
                else:
                    await agent.stop_coordination()
                return
            if current_status == MemberStatus.SHUTDOWN_REQUESTED:
                team_logger.info(
                    "finalize_member: shutting down team member {} on request",
                    member_name,
                )
                if await kv_cache_hooks.has_manageable_member_binding(agent):
                    await agent.stop_coordination(on_quiesced=_evict_member)
                else:
                    await agent.stop_coordination()
                if member is not None:
                    await member.update_status(MemberStatus.SHUTDOWN)
                return
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                # A cancelled member shell will not resume. Its resources must
                # close even when the leader could not persist STOPPED/PAUSED.
                await agent.stop_coordination()
                return
            team_logger.info(
                "finalize_member: pausing team member {}; marking READY for next assignment",
                member_name,
            )
            await agent.pause_coordination()
            await kv_cache_hooks.mark_ready_resident(agent)
            if member is not None:
                await member.update_status(MemberStatus.READY)
        except Exception as exc:
            team_logger.warning(
                "Failed to finalize team member {}: {}",
                member_name,
                exc,
            )

    async def pause(
        self,
        *,
        team_name: str,
        session_id: str,
    ) -> bool:
        """Pause the active runtime for ``(team_name, session_id)``.

        Returns ``False`` when no matching pool entry is found; the call
        is otherwise idempotent — pausing an already-PAUSED entry is a
        no-op success.
        """
        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None:
            team_logger.debug(
                "pause: no pool entry for team {} session {}; nothing to pause",
                team_name,
                session_id,
            )
            return False
        return await self._pause_entry(entry)

    async def _pause_entry(self, entry: ActiveTeam) -> bool:
        team_name, session_id = entry.team_name, entry.current_session_id
        if entry.state is RuntimeState.STOPPING:
            return False
        from openjiuwen.agent_teams.agent.coordination.kernel import PauseCleanupError

        try:
            await entry.agent.pause_coordination()
        except PauseCleanupError:
            # A partial pause must not accept new work while members may still
            # be exiting. Reuse the owned stop task and its bounded caller wait.
            try:
                await self._stop_entry(entry)
            except Exception as exc:
                team_logger.warning("Failed to stop team {} after pause failure: {}", team_name, exc)
            raise
        if entry.state is RuntimeState.STOPPING:
            return False
        entry.state = RuntimeState.PAUSED
        team_logger.info("pause: team {} session {} paused", team_name, session_id)
        return True

    async def interact(
        self,
        payload: InteractPayload | str | InteractiveInput,
        *,
        team_name: str,
        session_id: str,
    ) -> DeliverResult:
        """Route an interact payload through the active team's gate.

        ``payload`` accepts an ``InteractiveInput`` for pending leader
        interrupts, an :class:`InteractPayload` (one of
        ``GodViewMessage`` / ``OperatorMessage`` / ``HumanAgentMessage``),
        or a free-form ``str``. String inputs are parsed by
        :func:`parse_interact_str` exactly once at this layer:

        - ``# body`` → :class:`GodViewMessage` (leader DeepAgent).
        - ``$<name> body`` → :class:`HumanAgentMessage` driving that
          avatar.
        - Either form may be followed by one or more ``@<member>``
          recipients (e.g. ``# @m1 @m2 hi``); each known recipient
          becomes its own bus message and ``@all`` / ``@*`` collapses
          into a single broadcast.
        - No recognised prefix → :class:`GodViewMessage(body=payload)`.

        Recipients are strict-matched against the live roster after
        parsing (:func:`resolve_targets`). An ``@<member>`` that matches
        no roster row is not a routing directive — its mention folds
        back into a single no-mention message delivered to the channel
        default (leader for ``#``, avatar for ``$``) with the original
        text preserved, instead of writing a bus message to a
        non-existent member.

        Multi-recipient inputs fan out to multiple
        ``_dispatch_payload`` calls under the same gate ticket. The
        first failure short-circuits and is returned verbatim; on
        all-success the result carries the last message id (callers
        that need per-recipient ids should send recipients
        individually).

        Returns:
            ``DeliverResult.success(...)`` when the payload was handed off
            to the team. ``DeliverResult.failure("not_active")`` when no
            pool entry matches; ``DeliverResult.failure("gate_closed")``
            when the runtime is shutting down. Other failure reasons
            propagate from the underlying inbox.
        """
        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None:
            return DeliverResult.failure("not_active")
        if entry.state is RuntimeState.STOPPING:
            return DeliverResult.failure("stopping")

        if isinstance(payload, InteractiveInput):
            # resume_interrupt delivers now if a matching interrupt is pending,
            # queues the approval if the round is busy (e.g. the 2nd of N
            # permission-gated tool calls in one turn), or drops it when no
            # round is in flight (stale). Only the stale case surfaces the
            # unsupported_interactive_input failure that callers may recognise.
            ticket = await entry.interact_gate.admit()
            if ticket is None:
                return DeliverResult.failure("gate_closed")
            try:
                status = await entry.agent.resume_interrupt(payload)
                if status == "dropped":
                    return DeliverResult.failure("unsupported_interactive_input")
                return DeliverResult.success(None)
            finally:
                await entry.interact_gate.consume_done(ticket)

        try:
            external_event = (
                payload if isinstance(payload, ExternalTeamEvent) else ExternalTeamEvent.from_wire(payload)
            )
        except ValueError:
            return DeliverResult.failure("invalid_external_event")
        if external_event is not None:
            return await self._route_external_team_event(entry, external_event)

        if isinstance(payload, str):
            parsed = parse_interact_str(payload)
            payloads: list[InteractPayload] = parsed or [GodViewMessage(body=payload)]
        else:
            payloads = [payload]

        # A swarmflow human-session reply is addressed by correlation id, not a
        # roster member — route it straight to the run's reply topic before the
        # roster-matching dispatch would fold it as an unknown mention. It bypasses
        # the interact gate (a lightweight publish, not a leader round).
        reply = self._as_swarmflow_human_reply(payloads)
        if reply is not None:
            return await self._route_swarmflow_human_reply(
                entry, reply[0], reply[1], reply[2]
            )

        ticket = await entry.interact_gate.admit()
        if ticket is None:
            return DeliverResult.failure("gate_closed")
        try:
            # Strict-match ``@<member>`` recipients against the live
            # roster once we hold the ticket. Unknown mentions are not
            # routing directives — they fold back into a no-mention
            # message for the leader / avatar instead of silently
            # writing a bus message to a non-existent member.
            return await self.dispatch_payloads(entry.agent, payloads)
        finally:
            await entry.interact_gate.consume_done(ticket)

    @staticmethod
    def _as_swarmflow_human_reply(
        payloads: list[InteractPayload],
    ) -> Optional[tuple[str | None, str, str]]:
        """Detect a swarmflow human-session reply, returning ``(run_id, corr, answer)`` or None.

        A reply is a single ``HumanAgentMessage`` whose ``target`` is
        ``"swarmflow:<correlation_id>"`` (legacy) or
        ``"swarmflow:<run_id>:<correlation_id>"`` (run-scoped). Engine-style
        correlation ids contain colons; colon-count rules in
        ``parse_swarmflow_human_reply_target`` keep the two formats distinct.
        """
        prefix = "swarmflow:"
        if len(payloads) != 1:
            return None
        item = payloads[0]
        if not isinstance(item, HumanAgentMessage) or not item.target:
            return None
        if not item.target.startswith(prefix):
            return None
        rest = item.target[len(prefix):]
        if not rest:
            return None
        from openjiuwen.agent_teams.schema.events import parse_swarmflow_human_reply_target

        run_id, corr = parse_swarmflow_human_reply_target(rest)
        return (run_id, corr, item.body) if corr else None

    @staticmethod
    async def _route_swarmflow_human_reply(
        entry: "ActiveTeam",
        run_id: str | None,
        correlation_id: str,
        answer: str,
    ) -> DeliverResult:
        """Publish a swarmflow human reply on the run's dedicated reply topic."""
        from openjiuwen.agent_teams.schema.events import (
            EventMessage,
            TeamEvent,
            swarmflow_human_reply_topic,
        )

        backend = entry.agent.team_backend
        messager = getattr(backend, "messager", None) if backend is not None else None
        if messager is None:
            return DeliverResult.failure("no_messager")
        topic = swarmflow_human_reply_topic(
            entry.current_session_id, entry.team_name, run_id
        )
        message = EventMessage(
            event_type=TeamEvent.WORKFLOW_HUMAN_REPLY,
            payload={"correlation_id": correlation_id, "answer": answer},
            sender_id="user",
        )
        await messager.publish(topic_id=topic, message=message)
        return DeliverResult.success(None)

    @staticmethod
    async def _route_external_team_event(
        entry: "ActiveTeam",
        external_event: ExternalTeamEvent,
    ) -> DeliverResult:
        """Publish one externally received event on the active runtime's local bus."""
        try:
            event_payload = external_event.event.get_payload()
        except ValueError:
            return DeliverResult.failure("invalid_external_event")
        if event_payload.team_name != entry.team_name:
            return DeliverResult.failure("external_event_team_mismatch")

        backend = entry.agent.team_backend
        messager = getattr(backend, "messager", None) if backend is not None else None
        if messager is None:
            return DeliverResult.failure("no_messager")
        topic = external_event.topic.build(entry.current_session_id, entry.team_name)
        await messager.publish(topic_id=topic, message=external_event.event)
        return DeliverResult.success(None)

    @staticmethod
    async def dispatch_payloads(
        agent: "TeamAgent",
        payloads: list[InteractPayload],
    ) -> DeliverResult:
        """Resolve and dispatch interact payloads through the runtime router."""
        payloads = await TeamRuntimeManager._resolve_recipients(agent, payloads)

        last_result: DeliverResult = DeliverResult.success(None)
        for entry_payload in payloads:
            last_result = await TeamRuntimeManager._dispatch_payload(agent, entry_payload)
            if not last_result.ok:
                return last_result
        return last_result

    @staticmethod
    async def _resolve_recipients(
        agent: "TeamAgent",
        payloads: list[InteractPayload],
    ) -> list[InteractPayload]:
        """Validate ``@<member>`` recipients against the live roster.

        Backends expose ``get_member(name) -> TeamMember | None``; we
        adapt it to the boolean predicate :func:`resolve_targets` needs.
        When no backend is bound (god-view-only agent), there is no
        roster to match against and payloads pass through unchanged.
        """
        backend = agent.team_backend
        if backend is None:
            return payloads

        async def _member_exists(name: str) -> bool:
            """Roster predicate backed by the live team backend."""
            return await backend.member_exists(name)

        return await resolve_targets(payloads, member_exists=_member_exists)

    @staticmethod
    async def _dispatch_payload(agent: "TeamAgent", payload: InteractPayload) -> DeliverResult:
        backend = agent.team_backend
        if backend is None and not isinstance(payload, GodViewMessage):
            return DeliverResult.failure("no_team_backend")

        async def _reset_finalized_debate() -> None:
            from openjiuwen.agent_teams.debate import DebateRunState

            debate_state = getattr(backend, "debate_state", None)
            if isinstance(debate_state, DebateRunState):
                await debate_state.reset_finalized_leader_round()

        if isinstance(payload, GodViewMessage):
            # GodView is the explicit "talk straight to the leader's
            # DeepAgent" channel — no mention parsing here. Routing
            # decisions (``@<member>`` / ``# body`` / ``$<avatar>``)
            # live in ``parse_interact_str`` on the str-input boundary
            # and surface as concrete payload types of their own.
            await _reset_finalized_debate()
            from openjiuwen.agent_teams.context import get_session_id
            from openjiuwen.agent_teams.skill.request_scope import interactive_selection

            with interactive_selection(str(getattr(agent, "team_name", None) or ""), get_session_id(), payload.body):
                return await UserInbox.deliver_to_leader(agent.deliver_input, payload.body)
        if isinstance(payload, OperatorMessage):
            inbox = UserInbox(backend.message_manager)
            if payload.target is None:
                # Start all UNSTARTED members before broadcasting
                # so they subscribe to the event bus before the
                # MessageEvent is published.
                await agent.auto_start_all()
                await _reset_finalized_debate()
                result = await inbox.broadcast(payload.body)
                return result
            # Start the targeted member before delivering the message
            # so it subscribes to the event bus before MessageEvent
            # is published. Startup failure does not prevent message
            # persistence — the message stays in DB for later consumption.
            await agent.auto_start_member(payload.target)
            if payload.target == getattr(backend, "leader_member_name", None):
                await _reset_finalized_debate()
            result = await inbox.direct(payload.target, payload.body)
            return result
        if isinstance(payload, HumanAgentMessage):
            try:
                if payload.target is not None:
                    if payload.target in {"all", "*"}:
                        await agent.auto_start_all()
                    else:
                        await agent.auto_start_member(payload.target)
                elif payload.sender is not None:
                    await agent.auto_start_member(payload.sender)
                inbox = HumanAgentInbox(
                    backend,
                    backend.message_manager,
                    agent_lookup=agent.lookup_human_agent_runtime,
                )
                return await inbox.send(
                    payload.body,
                    to=payload.target,
                    sender=payload.sender,
                )
            except HumanAgentNotEnabledError:
                return DeliverResult.failure("human_agent_not_enabled")
            except UnknownHumanAgentError:
                return DeliverResult.failure("unknown_human_agent")
        return DeliverResult.failure(f"unknown_payload:{type(payload).__name__}")

    async def register_human_agent_inbound(
        self,
        *,
        team_name: str,
        session_id: str,
        member_name: str,
        callback: object,
    ) -> bool:
        """Register a team→user notification callback for one human agent.

        ``callback`` may be sync or async; the dispatcher awaits it when
        it returns an awaitable. Pass ``None`` to clear a prior
        registration. Returns ``False`` when no active runtime matches
        ``(team_name, session_id)``; raises ``KeyError`` (propagated
        from the backend) when ``member_name`` is not a registered
        human-agent member.
        """
        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None:
            return False
        backend = entry.agent.team_backend
        if backend is None:
            return False
        await backend.register_human_agent_inbound(member_name, callback)
        return True

    async def stop_team(
        self,
        *,
        team_name: str,
        session_id: str,
    ) -> bool:
        """Tear down the active TeamAgent runtime; preserve persisted data."""
        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None:
            team_logger.debug(
                "stop_team: no pool entry for team {} session {}; nothing to stop",
                team_name,
                session_id,
            )
            return False
        return await self._stop_entry(entry)

    async def _stop_entry(self, entry: ActiveTeam) -> bool:
        team_name, session_id = entry.team_name, entry.current_session_id
        entry.state = RuntimeState.STOPPING
        retry_stop = False
        if entry.stop_task is not None and entry.stop_task.done():
            retry_stop = entry.stop_task.cancelled() or entry.stop_task.exception() is not None
        if entry.stop_task is None or retry_stop:
            async def stop_owned_runtime() -> None:
                stop_t0 = time.perf_counter()
                await entry.agent.stop_coordination()
                await self._stop_monitor_event_bridge(entry)
                await self._pool.remove(team_name, expected=entry)
                team_logger.info(
                    "[{}] lifecycle_timing stop stop_team_total duration_ms={:.0f}",
                    team_name,
                    (time.perf_counter() - stop_t0) * 1000,
                )
                team_logger.info("stop_team: team {} session {} stopped and removed from pool", team_name, session_id)

            entry.stop_task = asyncio.create_task(stop_owned_runtime(), name=f"team-stop:{team_name}")
            # A timed-out/cancelled caller must not abandon ownership of cleanup.
            entry.stop_task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        done, _ = await asyncio.wait({entry.stop_task}, timeout=_TEAM_STOP_TIMEOUT_SECONDS)
        if not done:
            raise TimeoutError(f"Team {team_name} is still stopping; runtime retained")
        entry.stop_task.result()  # Propagate failures instead of falsely reporting a successful stop.
        return True

    async def get_monitor(
        self,
        *,
        team_name: str,
        session_id: str,
        hide_dm: bool = False,
    ) -> Optional[TeamMonitor]:
        """Return a TeamMonitor for the active runtime bound to ``(team_name, session_id)``.

        ``hide_dm`` forwards to :func:`create_monitor`; see ``TeamMonitor``
        for filtering semantics.
        """
        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None:
            return None
        # SDK/CLI consumers may call this from an asyncio task whose inherited
        # context belongs to another session. Bind the already-resolved target
        # session while the factory captures it; TeamMonitor rebinds that
        # captured value around each later database query.
        token = set_session_id(session_id)
        try:
            return create_monitor(entry.agent, hide_dm=hide_dm)
        finally:
            reset_session_id(token)

    async def list_active_teams(self) -> list["ActiveTeamInfo"]:
        """Return read-only snapshots of every team currently in the pool.

        Excludes the live ``TeamAgent`` and ``InteractGate`` references so
        SDK / CLI callers cannot mutate runtime state through the result.
        """
        return await self._pool.list_all_info()

    async def delete_team(
        self,
        team_name: str,
        session_ids: list[str],
        *,
        force: bool = False,
    ) -> bool:
        """Delete team runtime state, checkpoints, persisted metadata, and filesystem directory.

        Default ``force=False`` refuses while the team has an active
        runtime in the pool — callers must stop_team / pause_team first.
        ``force=True`` stops the active runtime in-line before tearing
        down persisted state, equivalent to ``stop_team`` then
        ``delete_team`` but skips the busy precondition.

        Cleanup steps (in order):
        1. Drop session dynamic tables
        2. Release checkpoints
        3. Delete team_info row (cascade removes members/tasks/messages)
        4. Remove ``team_home(team_name)`` filesystem directory

        The filesystem cleanup uses ``team_home`` from ``paths.py``, which
        covers the standard layout including shared workspace and member
        workspaces. User-customized workspace paths outside ``team_home``
        are not removed here.
        """
        if await self._pool.has_active(team_name):
            entry = await self._pool.get(team_name)
            active_session = entry.current_session_id if entry else "?"
            if not force:
                raise_error(
                    StatusCode.AGENT_TEAM_BUSY_INVALID,
                    team_name=team_name,
                    session_id=active_session,
                    reason="team has an active runtime; stop_team before delete_team or pass force=True",
                )
            if entry is not None:
                team_logger.info(
                    "delete_team(force=True) stopping active runtime team={} session={}",
                    team_name,
                    entry.current_session_id,
                )
                await self.stop_team(
                    team_name=team_name,
                    session_id=entry.current_session_id,
                )

        async def _remove_team_directory() -> None:
            """Best-effort removal shared by fresh and retried deletions."""
            await asyncio.to_thread(remove_team_workspace_alias, team_workspace_dir(team_name))
            team_dir = team_home(team_name)
            if team_dir.is_dir():
                try:
                    await asyncio.to_thread(shutil.rmtree, str(team_dir))
                    team_logger.info("Removed team directory: {}", team_dir)
                except Exception as exc:
                    team_logger.warning("Failed to remove team directory {}: {}", team_dir, exc)

        checkpointer = CheckpointerFactory.get_checkpointer()
        if session_ids:
            existing_session_ids: list[str] = []
            for session_id in session_ids:
                if await checkpointer.session_exists(session_id):
                    existing_session_ids.append(session_id)
            if not existing_session_ids:
                team_logger.info(
                    "delete_team: supplied sessions already released team={} sessions={} checkpointer={}",
                    team_name,
                    session_ids,
                    type(checkpointer).__name__,
                )
                await _remove_team_directory()
                return True
        else:
            existing_session_ids = []

        db_config: Optional[DatabaseConfig] = None
        if session_ids:
            release_info = await self._resolve_any_team_session_release_info(existing_session_ids)
            if release_info is None:
                raise RuntimeError(
                    "Cannot resolve team session release info for any supplied sessions: "
                    f"{session_ids}, aborting delete_team"
                )
            db_config = release_info.db_config

        from openjiuwen.agent_teams.spawn.shared_resources import get_shared_db

        db = get_shared_db(db_config)
        await db.initialize()
        from openjiuwen.agent_teams.external.cli_agent.session_cleanup import cleanup_external_cli_backend_sessions

        for session_id in session_ids:
            await cleanup_external_cli_backend_sessions(
                session_id=session_id,
                team_names=[team_name],
                db=db,
            )
        for session_id in session_ids:
            await db.drop_session_tables_by_id(session_id)
            if not await remove_session_worktrees(team_name, session_id):
                team_logger.warning("Failed to remove session worktrees for team={} session={}", team_name, session_id)

        for session_id in session_ids:
            await checkpointer.release(session_id)

        deleted = await db.team.delete_team(team_name)
        if not deleted:
            team_logger.info("Team {} already absent from team_info during delete", team_name)

        # Remove team filesystem directory (team_home) after database cleanup.
        # This covers the case where the caller has already stopped the runtime
        # (removing the pool entry) before calling delete_team, so we cannot
        # access TeamBackend._remove_cleanup_paths().
        await _remove_team_directory()

        # Reaching the desired terminal state is success even when a prior
        # attempt already removed the team_info row.  The cleanup above is
        # deliberately retried so partially-completed deletions can converge.
        return True

    async def reset_session(
        self,
        team_name: str,
        session_id: str,
        *,
        force: bool = True,
    ) -> bool:
        """Session-scoped reset for an interrupted team turn: clear ONLY the
        unfinished task board, KEEP the checkpoint (team memory: spec/context/
        allocator), the deliberation history (``team_message_<hash>``), the
        session worktrees, ``team_info`` row and member roster.

        Mirrors the normal-completion path: ``stop_team``/``finalize`` never
        release the checkpoint or drop tables, so the next ``chat.send`` on the
        same session_id sees ``session_exists=True`` -> ``team_in_session=True``
        -> ``COLD_RECOVER`` (``dispatch.py``) -> ``recover_from_session`` restores
        the leader with full team memory + LLM history. With the task board
        cleared, ``_nudge_idle_agent`` / ``stale_task`` find no incomplete tasks
        -> members idle, wait for the leader's new plan. So interrupt+new-query
        behaves like normal-completion+new-query (history preserved, members
        idle, leader re-plans), just without the unfinished tasks.

        Strict subset of ``delete_team`` scoped to a single ``session_id``:
        reuses force-stop, checkpoint existence-filter (idempotent early
        return), release-info resolution, shared-db teardown and external CLI
        backend cleanup; then clears ONLY task rows (keeps the table structure
        + ``team_message_<hash>`` / ``message_read_status_<hash>``); SKIPS
        ``checkpointer.release`` (keeps the bucket -> COLD_RECOVER, not
        NEW_TEAM_IN_SESSION), SKIPS ``db.team.delete_team`` (keeps team_info +
        roster), SKIPS ``team_home`` rmtree and ``remove_session_worktrees``
        (keeps the team directory + session worktrees, same as stop_team), and
        SKIPS the agent_ws_server session_dir/binding teardown.

        Returns:
            ``True`` if the session had no checkpoint (idempotent early return)
            OR every core clear step succeeded (task board rows + the leader's
            ``pending_resume`` marker both cleared and flushed).
            ``False`` if any core clear step failed (a DB error on the task
            board, or a checkpoint load/clear/flush error on the marker).
            ``stop_team`` already ran before the clears, and every clear step
            is idempotent, so the surviving state is retriable. Callers MUST
            treat ``False`` as "retry ``reset_session`` before the next
            ``chat.send``": proceeding on a ``False`` reset re-opens the
            stale paused-round resume this method prevents (the marker
            survives) and the kv_cache layer short-circuits its evict on
            ``False``. ``asyncio.CancelledError`` is never swallowed here --
            an outer cancel propagates (see ``_clear_inprocess_members_inflight``).
        """
        reset_failed = False
        if await self._pool.has_active(team_name):
            entry = await self._pool.get(team_name)
            if entry is not None:
                # Clear the leader's cold-resume marker on the LIVE session's
                # in-memory state whenever a live session exists (regardless of
                # force). The checkpoint blob is a per-session full-overwrite
                # save (AgentTeamStorage.save, inmemory.py:410-415 /
                # persistence.py:172-206); the live session's authoritative
                # flush is its own post_run (team_runner.py:291, idempotent via
                # _post_run_done, agent_team.py:99-103). A throwaway-session
                # clear below persists to the blob but leaves the live
                # session's in-memory copy carrying the marker -- its later
                # post_run flushes that stale copy back, the stomp. Clearing the
                # live in-memory here (a pure dict mutate via
                # session.update_state, metadata.py:135 -- no stream/close
                # interaction) makes the live session's eventual post_run flush
                # the already-cleared state. We deliberately do NOT
                # flush_checkpoint the live session here -- doing so before
                # stop_team -> stop_coordination -> harness.abort would persist
                # the leader's un-cleaned mid-round context; persistence is left
                # to the throwaway clear below (a freshly-loaded session, never
                # the live mid-round state). Decoupled from ``force`` so the
                # stomp is closed even when the caller resets without
                # force-stopping. Read team_session before stop_team:
                # release_session (session_manager.py:109-119) sets it to None
                # on teardown (in/after stop_coordination, not in post_run,
                # agent_team.py:98-103).
                live_session = _live_team_session(entry)
                if live_session is not None:
                    try:
                        from openjiuwen.agent_teams.runtime.metadata import clear_pending_resume

                        clear_pending_resume(live_session, team_name)
                    except Exception as e:  # noqa: BLE001
                        reset_failed = True
                        team_logger.warning(
                            "reset_session: failed to clear pending_resume on live "
                            "session team={} session={}: {}",
                            team_name,
                            session_id,
                            e,
                        )
                if force:
                    team_logger.info(
                        "reset_session(force=True) stopping active runtime team={} session={}",
                        team_name,
                        entry.current_session_id,
                    )
                    # Abort each in-process member's in-flight round BEFORE the
                    # stop_team/force_kill fallback. force_kill is a bare task.cancel
                    # that bypasses harness.abort, so without this the interrupted
                    # round's incomplete tool_call survives in the member's checkpoint
                    # and is restored by COLD_RECOVER pre_run -> the member resumes the
                    # old task instead of the leader's new dispatch. The abort's
                    # _cleanup_context_on_cancel drops the incomplete tool debris and
                    # keeps the UserMessage + completed tool pairs + history.
                    await _clear_inprocess_members_inflight(entry)
                    await self.stop_team(
                        team_name=team_name,
                        session_id=entry.current_session_id,
                    )

        checkpointer = CheckpointerFactory.get_checkpointer()
        if not await checkpointer.session_exists(session_id):
            team_logger.info(
                "reset_session: session has no checkpoint team={} session={} checkpointer={}",
                team_name,
                session_id,
                type(checkpointer).__name__,
            )
            # No checkpoint bucket to clear, but if the live-clear in the
            # has_active block above failed (reset_failed), surface it per the
            # C2 contract: the live session's in-memory marker was not cleared,
            # so its post_run could still create a marker blob -> stomp. For the
            # persistence checkpointer, session_exists is False until the first
            # post_run, so this is reachable while a run is still active.
            if reset_failed:
                return False
            return True

        release_info = await self._resolve_any_team_session_release_info([session_id])
        if release_info is None:
            raise RuntimeError(
                "Cannot resolve team session release info for session: "
                f"{session_id}, aborting reset_session"
            )
        db_config = release_info.db_config

        from openjiuwen.agent_teams.spawn.shared_resources import get_shared_db

        db = get_shared_db(db_config)
        await db.initialize()
        from openjiuwen.agent_teams.external.cli_agent.session_cleanup import cleanup_external_cli_backend_sessions

        await cleanup_external_cli_backend_sessions(
            session_id=session_id,
            team_names=[team_name],
            db=db,
        )
        # Clear ONLY the unfinished task board (rows), preserving the table
        # structure + team_message_<hash> deliberation history + read-status.
        # No checkpointer.release: keep the bucket so the next chat.send routes
        # through COLD_RECOVER (recover_from_session) with full team memory,
        # not NEW_TEAM_IN_SESSION (spec.build, fresh, no history).
        #
        # Both the task-board clear and the pending_resume clear below are CORE
        # semantics of reset (the former makes members idle on the new query;
        # the latter stops the next cold-recover resuming the paused round). A
        # failure in EITHER surfaces to the caller as a failed reset (return
        # False) -- not raised mid-way and not masked as success: stop_team
        # (above) already ran, and every clear step here is idempotent so the
        # surviving state is retriable. The caller MUST treat False as "retry
        # reset before chat.send" (see Returns); proceeding on a False reset
        # re-opens the stale paused-round resume this method exists to prevent.
        cleared = 0
        try:
            cleared = await db.clear_session_task_board_by_id(session_id)
        except Exception as e:  # noqa: BLE001
            reset_failed = True
            team_logger.warning(
                "reset_session: failed to clear task board team={} session={}: {}",
                team_name,
                session_id,
                e,
            )

        # Also drop the leader's cold-resume marker (pending_resume) from the
        # team checkpoint bucket. reset_session is the explicit "fresh start"
        # operator (the host calls it when the new query is NOT a continuation);
        # the bucket is kept for COLD_RECOVER, so without this the marker
        # survives and kernel.resume_paused_round resumes the paused round on
        # the next cold start instead of letting the leader re-plan on the new
        # query.
        try:
            from openjiuwen.agent_teams.runtime.metadata import clear_pending_resume

            resume_session = TeamRuntimeManager._build_session(session_id)
            await resume_session.pre_run()
            cleared_resume = clear_pending_resume(resume_session, team_name)
            if cleared_resume:
                await resume_session.flush_checkpoint()
        except Exception as e:  # noqa: BLE001
            reset_failed = True
            team_logger.warning(
                "reset_session: failed to clear pending_resume team={} session={}: {}",
                team_name,
                session_id,
                e,
            )

        team_logger.info(
            "reset_session: cleared task board rows (deleted {}) team={} session={} "
            "(checkpoint + team_message history + worktrees preserved -> COLD_RECOVER)",
            cleared,
            team_name,
            session_id,
        )
        if reset_failed:
            return False
        return True

    async def release_session(
        self,
        session_id: str,
        *,
        force: bool = False,
    ) -> None:
        """Release per-session dynamic tables for an agent team session.

        Default ``force=False`` refuses while any team is active on the
        session. ``force=True`` stops every team currently bound to the
        session, then proceeds with cleanup.
        """
        if not session_id:
            return

        active_teams = await self._pool.teams_for_session(session_id)
        if active_teams:
            if not force:
                blocked_names = ", ".join(t.team_name for t in active_teams)
                raise_error(
                    StatusCode.AGENT_TEAM_BUSY_INVALID,
                    team_name=blocked_names,
                    session_id=session_id,
                    reason="team(s) active on this session; stop_team or pause_team first, or pass force=True",
                )
            for team in active_teams:
                team_logger.info(
                    "release_session(force=True) stopping active team={} session={}",
                    team.team_name,
                    session_id,
                )
                # Clear pending_resume on the LIVE session's in-memory state
                # before stop_team, same rationale as reset_session's live
                # clear: the throwaway clear below persists to the blob but
                # leaves the live session's stale in-memory copy to be flushed
                # back by its later post_run (the stomp). Clearing the live
                # in-memory here makes the live session's eventual post_run
                # flush the already-cleared state. No live flush (would persist
                # un-cleaned mid-round context before stop_team -> harness.abort).
                live_session = _live_team_session(team)
                if live_session is not None:
                    try:
                        from openjiuwen.agent_teams.runtime.metadata import clear_pending_resume

                        clear_pending_resume(live_session, team.team_name)
                    except Exception as e:  # noqa: BLE001
                        team_logger.warning(
                            "release_session: failed to clear pending_resume on live "
                            "session team={} session={}: {}",
                            team.team_name,
                            session_id,
                            e,
                        )
                await self.stop_team(team_name=team.team_name, session_id=session_id)

        release_info = await self.resolve_team_session_release_info(session_id)
        if release_info is None:
            raise RuntimeError(f"Cannot resolve team session release info for {session_id}")

        from openjiuwen.agent_teams.spawn.shared_resources import get_shared_db

        db = get_shared_db(release_info.db_config)
        await db.initialize()
        from openjiuwen.agent_teams.external.cli_agent.session_cleanup import cleanup_external_cli_backend_sessions

        await cleanup_external_cli_backend_sessions(
            session_id=session_id,
            team_names=release_info.team_names,
            db=db,
        )
        await db.drop_session_tables_by_id(session_id)
        for team_name in release_info.team_names:
            if not await remove_session_worktrees(team_name, session_id):
                team_logger.warning("Failed to remove session worktrees for team={} session={}", team_name, session_id)

        # Clear the leader's cold-resume marker for every team on this session.
        # release_session keeps the checkpoint bucket (no checkpointer.release),
        # so without this pending_resume survives and a later cold-recover on
        # the same session_id would resume a stale paused round. Order is
        # irrelevant here -- drop_session_tables_by_id only touches the team DB
        # tables, not the checkpointer bucket -- so this runs after the worktree
        # loop purely for readability (no stop_team-after-clear race to avoid,
        # unlike reset_session: force stop_team already awaited at :1030-1036,
        # well before this point).
        try:
            from openjiuwen.agent_teams.runtime.metadata import clear_pending_resume

            resume_session = TeamRuntimeManager._build_session(session_id)
            await resume_session.pre_run()
            cleared_any = False
            for team_name in release_info.team_names:
                cleared_any |= clear_pending_resume(resume_session, team_name)
            if cleared_any:
                await resume_session.flush_checkpoint()
        except Exception as e:  # noqa: BLE001
            team_logger.warning(
                "release_session: failed to clear pending_resume session={}: {}",
                session_id,
                e,
            )

    @staticmethod
    async def _resolve_any_team_session_release_info(
        session_ids: list[str],
    ) -> Optional[TeamSessionReleaseInfo]:
        """Return the first parseable release info from the supplied sessions.

        Sessions that fail to parse or carry no team bucket are skipped and
        logged at warning level. ``None`` is returned only when every session
        was unusable; callers decide whether that should raise.
        """
        if not session_ids:
            return None

        for session_id in session_ids:
            try:
                release_info = await TeamRuntimeManager.resolve_team_session_release_info(session_id)
            except RuntimeError as exc:
                team_logger.warning(
                    "Skipping session {} during release-info resolution: {}",
                    session_id,
                    exc,
                )
                continue
            if release_info is None:
                continue
            return release_info

        return None

    @staticmethod
    async def resolve_team_session_release_info(session_id: str) -> Optional[TeamSessionReleaseInfo]:
        """Resolve session-scoped release info for persisted teams.

        Returns None when the session has no persisted team buckets. When
        one or more buckets exist, returns a release info object with all
        discovered team names and the first parseable db_config.

        Raises:
            RuntimeError: Team buckets exist but none can be parsed into a
                usable db_config.
        """
        if not session_id:
            return None

        from openjiuwen.agent_teams.schema.team import TeamRuntimeContext

        session = TeamRuntimeManager._build_session(session_id)
        try:
            await session.pre_run()
        except Exception as e:
            team_logger.warning("Failed to restore session state for %s: %s", session_id, e)
            return None

        teams = read_teams_bucket(session)
        if not teams:
            return None

        team_names = read_team_names_in_session(session)
        parse_errors: list[str] = []
        db_config: Optional[DatabaseConfig] = None

        for team_name, bucket in sorted(teams.items()):
            context_data = bucket.get("context")
            if context_data is None:
                parse_errors.append(f"team bucket '{team_name}' missing context")
                continue

            try:
                context = TeamRuntimeContext.model_validate(context_data)
            except Exception as e:
                parse_errors.append(f"team bucket '{team_name}' context parsing failed: {e}")
                continue

            if context.db_config is None:
                parse_errors.append(f"team bucket '{team_name}' db_config is missing")
                continue

            db_config = context.db_config
            break

        if db_config is None:
            details = "; ".join(parse_errors) if parse_errors else "no parseable team bucket found"
            raise RuntimeError(f"Cannot resolve team session release info for {session_id}: {details}")

        return TeamSessionReleaseInfo(
            team_names=sorted(team_names),
            db_config=db_config,
        )

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    async def _resolve_entry(
        self,
        *,
        team_name: str,
        session_id: str,
    ) -> Optional[ActiveTeam]:
        """Return the pool entry for the exact ``(team_name, session_id)`` pair."""
        entry = await self._pool.get(team_name)
        if entry is None or entry.current_session_id != session_id:
            return None
        return entry

    async def _check_activation_entry(self, team_name: str, expected: ActiveTeam | None) -> None:
        current = await self._pool.get(team_name)
        if current is not expected or (current is not None and current.state is RuntimeState.STOPPING):
            raise_error(
                StatusCode.AGENT_TEAM_BUSY_INVALID, team_name=team_name,
                session_id=getattr(current or expected, "current_session_id", "?"),
                reason="team runtime changed or is still stopping",
            )

    async def _inspect_session(
        self,
        spec: "TeamAgentSpec",
        team_session: AgentTeamSession,
        team_name: str,
    ) -> tuple[bool, bool, Optional[str]]:
        """Inspect the session checkpoint and team table.

        ``team_in_session`` comes from the checkpoint bucket; ``team_in_db``
        comes from the static team table queried via the spec's resolved
        ``DatabaseConfig``. Both reads are required by the dispatch truth
        table — the team-table query is what distinguishes CREATE from
        NEW_TEAM_IN_SESSION when the session is fresh and no warm pool
        entry exists.
        """
        from openjiuwen.agent_teams.spawn.shared_resources import get_shared_db

        checkpointer = CheckpointerFactory.get_checkpointer()
        session_exists = await checkpointer.session_exists(team_session.get_session_id())
        await team_session.pre_run()
        if not session_exists:
            team_in_session = False
            team_db_state = None
        else:
            team_in_session = read_team_namespace(team_session, team_name) is not None
            team_db_state = read_team_db_state(team_session, team_name)

        db = get_shared_db(spec.resolve_db_config())
        await db.initialize()
        team_in_db = await db.team.team_exists(team_name)
        return team_in_session, team_in_db, team_db_state

    async def _apply_action(
        self,
        action: RunAction,
        *,
        spec: "TeamAgentSpec",
        team_session: AgentTeamSession,
        pool_entry: Optional[ActiveTeam],
        inputs: object,
    ) -> TeamRuntimeActivation:
        """Execute the side effects implied by ``action`` and update the pool."""
        team_name = spec.team_name
        session_id = team_session.get_session_id()
        kind = action.kind

        if kind in _REJECT_KINDS:
            agent = pool_entry.agent if pool_entry is not None else None
            team_logger.warning(
                "run_agent_team_streaming rejected for team {} session {}: {}",
                team_name,
                session_id,
                action.reason or kind.value,
            )
            return TeamRuntimeActivation(agent=agent, session=team_session, action=action)

        if kind is RunActionKind.RESUME_FROM_PAUSE:
            if pool_entry is None:
                raise RuntimeError(f"{kind.value} requires an active pool entry")
            await self._pre_run_with_inputs(team_session, inputs)
            # Reconcile tip capabilities onto the paused live agent's mounted
            # spec / allocator before the gate opens. Pause reuse deliberately
            # skips rebuild, so without this overlay subsequent spawn /
            # configure would still see first-mount model / skills / pool.
            # The already-running DeepAgent/harness is not rebuilt here — see
            # TeamAgent.apply_runtime_capabilities and F_84.
            if spec is not None and pool_entry.agent is not None:
                pool_entry.agent.apply_runtime_capabilities(spec)
            await self._check_activation_entry(team_name, pool_entry)
            await pool_entry.interact_gate.reset()
            await self._check_activation_entry(team_name, pool_entry)
            pool_entry.state = RuntimeState.RUNNING
            return TeamRuntimeActivation(agent=pool_entry.agent, session=team_session, action=action)

        # Cold paths — no pool entry. ``activate`` has already torn down
        # any stale entry from a different session before reaching here.
        if kind is RunActionKind.COLD_RECOVER:
            # Lazy import: TeamAgent's module pulls in heavy deps (rails,
            # prompts) that the rest of manager.py doesn't need at import time.
            from openjiuwen.agent_teams.agent.team_agent import TeamAgent

            # Recover only the leader here. Teammate recovery is a coordination
            # concern owned by the leader's ``coordination.start`` (which calls
            # ``recover_team`` once the leader's runtime is live); the activation
            # is always streamed right after, so spawning teammates eagerly here
            # would just rebuild the same members the coordination start spawns
            # — a redundant second restart per teammate every cold recover.
            agent = TeamAgent.recover_from_session(team_session, team_name, runtime_spec=spec)
        elif kind is RunActionKind.NEW_TEAM_IN_SESSION:
            await self._pre_run_with_inputs(team_session, inputs)
            agent = spec.build()
            await agent.resume_for_new_session(team_session)
            # team_in_db is True at this point — the team row exists, so there
            # may be teammate rows left over from before the stop (status
            # STOPPED / PAUSED / etc). Those original members are replayed onto
            # the new session by the leader's ``coordination.start`` (which calls
            # ``recover_team`` once the leader runtime is live, then iterates the
            # DB members); the activation is streamed right after, so recovering
            # them eagerly here would just rebuild the same members a second
            # time. ``_flush_team_manifest`` persists only the leader config, so
            # it has no dependency on teammates being spawned first.
            await self._flush_team_manifest(agent, team_session)
        elif kind is RunActionKind.CREATE:
            await self._pre_run_with_inputs(team_session, inputs)
            agent = spec.build()
            await self._flush_team_manifest(agent, team_session)
        else:
            raise RuntimeError(f"Unhandled RunActionKind: {kind!r}")

        await self._check_activation_entry(team_name, None)
        entry = ActiveTeam(
            team_name=team_name, agent=agent, current_session_id=session_id, state=RuntimeState.RUNNING,
            monitor_event_bridge=await self._start_monitor_event_bridge(agent, team_name, session_id),
        )
        try:
            await self._pool.add(entry)
        except BaseException:
            await self._stop_monitor_event_bridge(entry)
            raise
        return TeamRuntimeActivation(agent=agent, session=team_session, action=action)

    @staticmethod
    def _build_session(
        session: str | AgentTeamSession | None,
    ) -> AgentTeamSession:
        if isinstance(session, AgentTeamSession):
            session.set_source_metadata_enabled(False)
            return session
        if isinstance(session, str):
            return create_agent_team_session(session_id=session, source_metadata_enabled=False)
        return create_agent_team_session(source_metadata_enabled=False)

    @staticmethod
    async def _pre_run_with_inputs(session: AgentTeamSession, inputs: object) -> None:
        """Run ``session.pre_run`` only forwarding ``inputs`` when it's a dict."""
        await session.pre_run(inputs=inputs if isinstance(inputs, dict) else None)

    @staticmethod
    async def _flush_team_manifest(agent: "TeamAgent", session: AgentTeamSession) -> None:
        """Persist the minimum team manifest before exposing runtime_ready."""
        agent.persist_session_manifest(session)
        await session.flush_checkpoint()


_REJECT_KINDS = frozenset(
    {
        RunActionKind.REJECT_RUNNING,
        RunActionKind.REJECT_ORPHANED,
        RunActionKind.REJECT_INCONSISTENT,
    }
)
