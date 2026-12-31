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
from dataclasses import dataclass, replace
from collections.abc import Awaitable, Callable
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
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
    GroupChatMessage,
    HumanAgentInbox,
    HumanAgentMessage,
    HumanAgentNotEnabledError,
    HumanAgentToolCall,
    InteractPayload,
    OperatorMessage,
    UnknownHumanAgentError,
    UserInbox,
)
from openjiuwen.agent_teams.interaction.router import (
    parse_interact_str,
    resolve_targets,
)
from openjiuwen.agent_teams.models.pool import _entry_signature
from openjiuwen.agent_teams.monitor import (
    TeamMonitor,
    create_monitor,
)
from openjiuwen.agent_teams.paths import team_home
from openjiuwen.agent_teams.runtime.dispatch import (
    RunAction,
    RunActionKind,
    decide_run_action,
)
from openjiuwen.agent_teams.runtime.metadata import (
    clear_pending_model_remap,
    merge_pending_model_remap,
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
from openjiuwen.agent_teams.schema.status import MemberStatus
from openjiuwen.agent_teams.tools.database import DatabaseConfig
from openjiuwen.agent_teams.worktree.session_cleanup import remove_session_worktrees
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, raise_error
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.common.run_context import RunContext
from openjiuwen.core.context_engine.context.cancellation import (
    CancellationCause,
    clear_cancellation_cause,
    mark_cancellation_cause,
)
from openjiuwen.core.session.agent_team import (
    Session as AgentTeamSession,
)
from openjiuwen.core.session.agent_team import (
    create_agent_team_session,
)
from openjiuwen.core.session.checkpointer import CheckpointerFactory
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.harness_protocol.state import HarnessState
from openjiuwen.harness.schema.deep_agent_spec import supports_member_preparation

if TYPE_CHECKING:
    from openjiuwen.agent_teams import extensions as team_extensions
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.experts.catalog import ExpertCatalog
    from openjiuwen.agent_teams.organization.runtime import OrganizationRuntimeManager
    from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
    from openjiuwen.core.events.protocol import ExtensionEventBusProtocol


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


# A resumed approval round clears sibling interrupt state until it commits
# again. The click arrives while that round is still running. The wait is
# outside the interact gate, and a confirmed id mismatch does not enter it.
_INTERRUPT_RESUME_BUSY_WAIT_SECONDS = 15.0
_INTERRUPT_RESUME_UNOWNED_WAIT_SECONDS = 15.0
_INTERRUPT_RESUME_RETRY_DELAY_SECONDS = 0.25
# How often the model switch checks whether the rounds that were executing
# when it started have ended.
_MODEL_SWITCH_ROUND_WAIT_SECONDS = 0.5


@dataclass(frozen=True, slots=True)
class ModelSwitchResult:
    """Outcome of switching the session model of a pooled team in place."""

    kind: Literal["switched", "busy", "failed"]
    detail: str = ""


def _agent_model(agent: object) -> object:
    """Return the model an agent runs on: its allocated one, or else its role's."""
    from openjiuwen.agent_teams.agent.team_agent import agent_model

    return agent_model(agent)


def _session_model_identity(model: object) -> tuple[str, str] | None:
    """Return ``(model name, endpoint)`` of a member model config, or ``None``."""
    from openjiuwen.agent_teams.agent.team_agent import session_model_identity

    return session_model_identity(model)


def _agent_label(agent: object) -> str:
    """Return the name of an agent for a log line."""
    return str(getattr(agent, "member_name", None) or "leader")


def _switchable_in_place(agent: object) -> bool:
    """Return whether ``agent`` runs on a harness whose model can be replaced.

    External CLI members and a leader on an external harness run on another
    kind of runtime. It cannot replace its model, so a team with such an
    agent changes models only through a rebuild.
    """
    harness = getattr(agent, "harness", None)
    return harness is None or callable(getattr(harness, "replace_model", None))


def _member_round_in_flight(agent: object) -> bool:
    """Return whether ``agent`` still has a round that can restore a pending interrupt."""
    probe = getattr(agent, "has_in_flight_round", None)
    if not callable(probe):
        return False
    try:
        if probe():
            return True
        # PAUSING can still restore an interrupt cleared by its current round.
        harness = getattr(agent, "harness", None)
        return getattr(harness, "state", None) is HarnessState.PAUSING
    except Exception:
        team_logger.warning("interrupt resume could not read in-flight round state", exc_info=True)
        return False


def _holds_a_different_interrupt(teammate: object) -> bool:
    """Return whether ``teammate`` is paused on an interrupt this answer did not select.

    Admission already resumes a member whose pending matches the answer.
    A member with a different pending interrupt is not the round that may
    restore this card.
    """
    probe = getattr(teammate, "has_pending_interrupt", None)
    if not callable(probe):
        return False
    try:
        return bool(probe())
    except Exception:
        team_logger.warning("interrupt resume could not read pending interrupt state", exc_info=True)
        return True


def _in_flight_teammate_may_own_answer(leader: "TeamAgent") -> bool:
    """Return whether a teammate round may still restore a cleared interrupt.

    The leader's own running round is reported as ``interrupt_resume_busy``
    by ``resume_interrupt``. This probe is only for a teammate whose pending
    state was cleared while that teammate's round is still running. Another
    member that is running, or paused on its own card, is not that round.
    """
    spawn_manager = getattr(leader, "spawn_manager", None)
    handles = getattr(spawn_manager, "spawned_handles", {}) or {}
    for handle in handles.values():
        teammate = getattr(handle, "agent_ref", None)
        if teammate is None or teammate is leader or not _member_round_in_flight(teammate):
            continue
        if _holds_a_different_interrupt(teammate):
            continue
        return True
    return False


def _wait_for_sibling_interrupt(leader: "TeamAgent", result: DeliverResult) -> bool:
    """Return whether this rejection is the in-flight sibling-approval race.

    A confirmed id mismatch is final. An empty pending list is retried only
    while a teammate round may write that state back. Neither that round nor
    its completion proves this answer was consumed.
    """
    if result.reason == "interrupt_resume_busy":
        return True
    if result.reason != "interrupt_resume_unavailable":
        return False
    return _in_flight_teammate_may_own_answer(leader)


def _advance_stream_activity_epoch(agent: object) -> tuple[tuple[str, int] | None, bool]:
    """Advance the leader stream's activity epoch before admitting work.

    Returns ``(epoch_token, cancelled_pending_idle)``, where
    ``cancelled_pending_idle`` is ``True`` only when this call cancelled an
    already-armed ``team.idle`` debounce timer.
    """
    controller = getattr(agent, "stream_controller", None)
    advance = getattr(controller, "advance_activity_epoch", None)
    if not callable(advance):
        return None, False
    had_pending_idle = bool(getattr(controller, "has_pending_team_idle", False))
    token = advance()
    if not isinstance(token, tuple) or len(token) != 2:
        return None, False
    stream_id, epoch = token
    if isinstance(stream_id, str) and isinstance(epoch, int):
        return (stream_id, epoch), had_pending_idle
    return None, False


def _reschedule_stream_idle_if_idle(agent: object) -> None:
    """Re-arm the leader's idle debounce when an armed timer was cancelled."""
    controller = getattr(agent, "stream_controller", None)
    reschedule = getattr(controller, "reschedule_team_idle_if_idle", None)
    if callable(reschedule):
        reschedule()


def _attach_activity_epoch(
    result: DeliverResult,
    epoch_token: tuple[str, int] | None,
) -> DeliverResult:
    """Stamp ``(stream_id, activity_epoch)`` onto a successful ``DeliverResult``."""
    if not result.ok or epoch_token is None:
        return result
    return replace(result, stream_id=epoch_token[0], activity_epoch=epoch_token[1])


def _payloads_wake_team_activity(payloads: list[InteractPayload]) -> bool:
    """Return whether dispatching ``payloads`` can wake asynchronous team work."""
    for item in payloads:
        if isinstance(
            item,
            (GodViewMessage, OperatorMessage, HumanAgentMessage, HumanAgentToolCall),
        ):
            return True
        if isinstance(item, GroupChatMessage) and bool(item.mentions):
            return True
    return False


async def _admit_interactive_input(
    leader: "TeamAgent",
    payload: InteractiveInput,
    run_context: RunContext | None,
) -> DeliverResult:
    """Admit an answer on the leader, then on the in-process teammate that owns it."""
    result = await leader.resume_interrupt(payload, run_context=run_context)
    # The leader being busy is its own round, not proof it owns this card.
    # A teammate can be idle with the permission interrupt while the leader
    # keeps working. A confirmed mismatch or an empty pending list can also
    # belong to an in-process teammate.
    if result.ok or result.reason not in {
        "unsupported_interactive_input",
        "interrupt_resume_unavailable",
        "interrupt_resume_busy",
    }:
        return result
    spawn_manager = getattr(leader, "spawn_manager", None)
    handles = getattr(spawn_manager, "spawned_handles", {})
    for handle in list(handles.values()):
        teammate = getattr(handle, "agent_ref", None)
        if teammate is None or teammate is leader:
            continue
        owns = getattr(teammate, "owns_pending_interrupt_answer", None)
        if owns is None or not owns(payload):
            continue
        try:
            member_result = await teammate.resume_interrupt(payload, run_context=run_context)
        except BaseError:
            team_logger.warning(
                "teammate interrupt resume failed before admission; keeping the answer unclaimed",
                exc_info=True,
            )
            return DeliverResult.failure("interrupt_resume_unavailable")
        if member_result.ok or member_result.reason != "unsupported_interactive_input":
            return member_result
    if result.reason != "unsupported_interactive_input":
        return result
    if (
        callable(getattr(leader, "has_pending_interrupt", None))
        and not _holds_a_different_interrupt(leader)
        and _in_flight_teammate_may_own_answer(leader)
    ):
        # An empty leader cannot settle ownership while a member may restore it.
        return DeliverResult.failure("interrupt_resume_unavailable")
    return result


async def _resume_interactive_input(
    leader: "TeamAgent",
    payload: InteractiveInput,
    run_context: RunContext | None,
) -> DeliverResult:
    """Admit an answer on the leader, then on the in-process teammate that owns it.

    A teammate is selected only when its current pending fully matches. The
    teammate's existing ``resume_interrupt`` still decides the receipt. Handles
    without an in-process agent keep the leader receipt; those members continue
    to consume the durable approval mail they already poll.

    Parallel permission cards share one round. Admitting the first answer
    clears the others until that round commits them again. Retrying that
    window is :func:`_resume_interactive_input_when_ready`, which waits
    outside the interact gate.
    """
    return await _admit_interactive_input(leader, payload, run_context)


async def _resume_interactive_input_when_ready(
    leader: "TeamAgent",
    attempt: Callable[[], Awaitable[DeliverResult]],
) -> DeliverResult:
    """Retry a sibling-approval race without holding the interact gate.

    ``attempt`` admits one gate ticket, tries once, and releases the ticket
    before this function sleeps. A closed gate or a confirmed mismatch
    returns immediately.
    """
    busy_deadline: float | None = None
    unowned_deadline: float | None = None
    while True:
        result = await attempt()
        if result.ok:
            return result
        owner_in_flight = (
            result.reason == "interrupt_resume_unavailable"
            and _in_flight_teammate_may_own_answer(leader)
        )
        if owner_in_flight:
            # The running round may restore a sibling interrupt. Waiting only
            # bounds retries; it does not establish this answer's consumption.
            now = time.monotonic()
            if unowned_deadline is None:
                unowned_deadline = now + _INTERRUPT_RESUME_UNOWNED_WAIT_SECONDS
            if now < unowned_deadline:
                await asyncio.sleep(_INTERRUPT_RESUME_RETRY_DELAY_SECONDS)
                continue
            return result
        if not _wait_for_sibling_interrupt(leader, result):
            return result
        now = time.monotonic()
        if busy_deadline is None:
            busy_deadline = now + _INTERRUPT_RESUME_BUSY_WAIT_SECONDS
        if now >= busy_deadline:
            return result
        await asyncio.sleep(_INTERRUPT_RESUME_RETRY_DELAY_SECONDS)


class TeamRuntimeManager:
    """Owns the in-process ``TeamRuntimePool`` and runs the dispatch + side-effect cycle."""

    def __init__(self) -> None:
        self._pool: TeamRuntimePool = TeamRuntimePool()
        self._organization_runtime_manager: "OrganizationRuntimeManager | None" = None
        self._extension_bus: "ExtensionEventBusProtocol | None" = None
        # One switch for a team at a time, by team name.
        self._model_switch_locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def set_expert_catalog(catalog: "ExpertCatalog | None") -> None:
        """Inject the host's expert locating protocol (``None`` removes it).

        Leaders assembled afterwards get ``view_experts`` /
        ``view_expert_groups`` / ``spawn_expert``; without a catalog the three
        tools are not registered. The catalog is process-scoped (see
        ``openjiuwen.agent_teams.experts.catalog``).
        """
        from openjiuwen.agent_teams.experts.catalog import set_process_expert_catalog

        set_process_expert_catalog(catalog)

    @staticmethod
    def expert_catalog() -> "ExpertCatalog | None":
        """The injected expert catalog, or ``None``."""
        from openjiuwen.agent_teams.experts.catalog import get_process_expert_catalog

        return get_process_expert_catalog()

    @property
    def pool(self) -> TeamRuntimePool:
        """Process-local TeamRuntimePool tracking active team runtimes."""
        return self._pool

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

    @property
    def organization_runtime_manager(self) -> "OrganizationRuntimeManager":
        """Process-local organization binder for already-active teams."""

        if self._organization_runtime_manager is None:
            from openjiuwen.agent_teams.organization.runtime import OrganizationRuntimeManager

            self._organization_runtime_manager = OrganizationRuntimeManager(self)
        return self._organization_runtime_manager

    async def activate(
        self,
        spec: "TeamAgentSpec",
        session: str | AgentTeamSession | None,
        inputs: object = None,
        *,
        preserve_conversation_mode: bool = False,
    ) -> TeamRuntimeActivation:
        """Resolve the TeamAgent to run for the target team/session."""
        team_session = TeamRuntimeManager._build_session(session)
        target_session_id = team_session.get_session_id()
        team_name = spec.team_name

        pool_entry = await self._pool.get(team_name)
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

        # A paused runtime can outlive the request that selected its model.
        # If the newly assembled spec carries a different model pool/strategy,
        # discard that paused Agent so dispatch takes the cold-recovery path
        # and rebuilds it from the current model selection.  A running team is
        # intentionally left alone; its request is rejected by the normal
        # dispatch gate rather than being torn down mid-turn.
        if pool_entry is not None and pool_entry.state == RuntimeState.PAUSED:
            live_team_spec = pool_entry.agent.runtime_context.team_spec
            live_pool = list(live_team_spec.model_pool or []) if live_team_spec is not None else []
            live_strategy = live_team_spec.model_pool_strategy if live_team_spec is not None else None
            requested_pool = list(spec.model_pool or [])
            requested_strategy = spec.model_pool_strategy
            live_pool_signature = [_entry_signature(entry) for entry in live_pool]
            requested_pool_signature = [_entry_signature(entry) for entry in requested_pool]
            selection_changed = live_pool_signature != requested_pool_signature or (
                (live_pool_signature or requested_pool_signature) and live_strategy != requested_strategy
            )
            change_reason = "pool" if live_pool_signature != requested_pool_signature else "strategy"
            if not selection_changed:
                # The session's model can be switched while the team is paused,
                # and the pool does not show it: selecting a single model keeps
                # every configured endpoint in the pool. A paused leader still
                # runs the model it was built on, so a different model for this
                # request rebuilds it from the current selection.
                from openjiuwen.agent_teams.agent.team_agent import requested_session_model

                live_identity = _session_model_identity(_agent_model(pool_entry.agent))
                requested_identity = _session_model_identity(requested_session_model(spec))
                if live_identity and requested_identity and live_identity != requested_identity:
                    selection_changed = True
                    change_reason = "session_model"
            if selection_changed:
                team_logger.info(
                    "activate: model {} changed for paused team {}; rebuilding runtime",
                    change_reason,
                    team_name,
                )
                await self.stop_team(team_name=team_name, session_id=target_session_id)
                pool_entry = None
        requested_mode = self._conversation_mode(inputs)
        if pool_entry is not None and requested_mode is not None and not preserve_conversation_mode:
            if getattr(getattr(pool_entry.agent, "team_backend", None), "conversation_mode", "team") != requested_mode:
                raise ValueError("Team conversation mode cannot change within a session")
        team_in_session, team_in_db, team_db_state = await self._inspect_session(
            spec,
            team_session,
            team_name,
        )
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
        activation = await self._apply_action(
            action,
            spec=spec,
            team_session=team_session,
            pool_entry=pool_entry,
            inputs=inputs,
        )
        backend = getattr(activation.agent, "team_backend", None)
        if backend is not None and hasattr(backend, "bind_group_session"):
            backend.bind_group_session(target_session_id)
        if activation.agent is not None:
            await self.organization_runtime_manager.ensure_control_tools(
                activation.agent,
                session_id=target_session_id,
            )
            # A cold-recovered TeamBackend is rebuilt before the process-local
            # organization registry exists. Rehydrate the durable membership
            # before the leader starts, so the first post-restart LLM turn is
            # given the organization task-pool tools rather than team-only
            # fallbacks.
            await self.organization_runtime_manager.ensure_team_binding(
                team_id=team_name,
                session_id=target_session_id,
                agent=activation.agent,
            )
        return activation

    async def switch_model(
        self,
        team_name: str,
        session_id: str,
        spec: "TeamAgentSpec",
        *,
        on_model_replaced: Callable[["TeamAgent"], Awaitable[None]] | None = None,
    ) -> ModelSwitchResult:
        """Switch the session model of a running team without restarting it.

        Switches for one team run one after the other: each one finds the
        team as the previous one left it, and keeps the polls paused until
        it has replaced the model.

        Every agent that runs on the team's session model moves to the model
        ``spec`` selects for the leader. The new model's clients are built
        first, then the saved team state and the member rows change, then the
        running agents. So when this raises, either nothing was changed or
        every running agent still runs on its old model.

        ``switched`` means the team runs on that model from now on. ``busy``
        means an agent was waiting for the user's answer or approval; such a
        round does not end by itself, so the switch does not wait for it. A
        round that is merely executing is waited for: it ends on the agent's
        current model, and the replacement happens between two rounds.
        ``failed`` means the team cannot be switched in place; ``detail`` says
        why. Nothing is changed in the last two cases. A team that is not
        running in this process, a paused one for example, is not switched
        here: the next ``activate`` builds it again on the requested model.
        ``on_model_replaced`` runs for each replaced agent, so the host can
        move parts of its own that depend on the model.
        """
        lock = self._model_switch_locks.setdefault(team_name, asyncio.Lock())
        async with lock:
            return await self._switch_model_alone(
                team_name, session_id, spec, on_model_replaced=on_model_replaced
            )

    async def _switch_model_alone(
        self,
        team_name: str,
        session_id: str,
        spec: "TeamAgentSpec",
        *,
        on_model_replaced: Callable[["TeamAgent"], Awaitable[None]] | None,
    ) -> ModelSwitchResult:
        """``switch_model`` for one team; the caller holds the team's switch lock."""
        from openjiuwen.agent_teams.agent.team_agent import requested_session_model

        pool_entry = await self._pool.get(team_name)
        if (
            pool_entry is None
            or pool_entry.current_session_id != session_id
            or pool_entry.state != RuntimeState.RUNNING
        ):
            return ModelSwitchResult("failed", "the team is not running in this process")
        leader = pool_entry.agent
        live_identity = _session_model_identity(_agent_model(leader))
        model = requested_session_model(spec)
        identity = _session_model_identity(model)
        if live_identity is None or identity is None or model is None:
            return ModelSwitchResult("failed", "the team does not run on a single model")
        if live_identity == identity:
            return ModelSwitchResult("switched")

        members: list["TeamAgent"] = []
        for member_name, handle in leader.spawn_manager.spawned_handles.items():
            if not getattr(handle, "is_alive", False):
                continue
            member = getattr(handle, "agent_ref", None)
            if member is None:
                return ModelSwitchResult("failed", f"member {member_name!r} runs in another process")
            members.append(member)

        agents = [leader, *members]
        # Checked before anything is paused or changed.
        for agent in agents:
            if not _switchable_in_place(agent):
                name = getattr(agent, "member_name", None) or "leader"
                return ModelSwitchResult("failed", f"agent {name!r} runs on a third-party runtime")
        polls_paused: list["TeamAgent"] = []
        try:
            # The polls are paused first, so that no poll wakes an agent
            # before the replacement.
            for agent in agents:
                if await agent.coordination.pause_polls():
                    polls_paused.append(agent)
            outcome = self._refused_while_an_agent_waits_for_user(agents)
            if outcome is None:
                outcome = await self._wait_for_rounds(team_name, pool_entry, agents)
            if outcome is not None:
                return outcome
            replaced = await self._switch_team_model(leader, members, model, live_identity[0], spec)
        finally:
            # Polls that were already paused, for a standby team for example,
            # are left alone.
            for agent in reversed(polls_paused):
                await agent.coordination.resume_polls()
        if on_model_replaced is not None:
            for agent in replaced:
                await on_model_replaced(agent)
        # A member with unfinished work continues on the new model, as it does
        # after a start: its board survey wakes it only if there is work for it.
        for member in replaced[1:]:
            await member.coordination.enqueue_initial_task_poll()
        return ModelSwitchResult("switched")

    @staticmethod
    def _refused_while_an_agent_waits_for_user(agents: list["TeamAgent"]) -> ModelSwitchResult | None:
        """Return ``busy`` when an agent's round is suspended until the user answers or approves something.

        Such a round does not end by itself, so the switch does not wait for
        it.
        """
        waiting = [agent for agent in agents if agent.has_pending_interrupt()]
        if not waiting:
            return None
        team_logger.info(
            "switch_model: an agent is waiting for the user, not switching: {}",
            [_agent_label(agent) for agent in waiting],
        )
        return ModelSwitchResult("busy")

    async def _wait_for_rounds(
        self,
        team_name: str,
        pool_entry: "ActiveTeam",
        agents: list["TeamAgent"],
    ) -> ModelSwitchResult | None:
        """Wait for the rounds that are executing when the switch starts.

        A round that is already running ends on the agent's current model, for
        example one that a poll started just before the polls were paused. No
        further round starts that way meanwhile.

        Returns:
            ``None`` once no agent is executing. ``failed`` when the team
            stopped running in this process while the switch waited.
            ``busy`` when an agent comes to wait for the user.
        """
        waiting = self._executing(agents)
        if not waiting:
            return None
        team_logger.info(
            "switch_model: waiting for {} agent(s) to finish their round: {}",
            len(waiting),
            [_agent_label(agent) for agent in waiting],
        )
        while True:
            await asyncio.sleep(_MODEL_SWITCH_ROUND_WAIT_SECONDS)
            entry = await self._pool.get(team_name)
            if entry is not pool_entry or entry.state != RuntimeState.RUNNING:
                team_logger.info("switch_model: team {} stopped running while the switch waited for it", team_name)
                return ModelSwitchResult("failed", "the team is not running in this process")
            outcome = self._refused_while_an_agent_waits_for_user(agents)
            if outcome is not None:
                return outcome
            if not self._executing(agents):
                return None

    @staticmethod
    def _executing(agents: list["TeamAgent"]) -> list["TeamAgent"]:
        """Return the agents that are executing a round."""
        return [agent for agent in agents if _member_round_in_flight(agent)]

    @staticmethod
    async def _switch_team_model(
        leader: "TeamAgent",
        members: list["TeamAgent"],
        model: Any,
        old_name: str,
        spec: "TeamAgentSpec",
    ) -> list["TeamAgent"]:
        """Move the leader and the members on ``old_name`` to ``model``.

        Every agent must be idle. The new clients are built before anything
        is changed, so an error there leaves the team as it is. Returns the
        agents that were replaced, the leader first.
        """
        team_session = leader.session_manager.team_session
        backend = leader.team_backend
        if team_session is None or backend is None:
            raise_error(
                StatusCode.AGENT_TEAM_STATE_INVALID,
                reason="the team has no session or backend to switch the model on",
            )
        team_name = backend.team_name
        # The leader and the members on the team's model move. A member on a
        # model of its own keeps that model.
        replaced = [leader]
        for member in members:
            member_identity = _session_model_identity(_agent_model(member))
            if member_identity is not None and member_identity[0] == old_name:
                replaced.append(member)
        # Everything that can fail happens before anything is changed.
        clients = [model.build() for _ in replaced]
        # Saved records first. A switch interrupted after this point is finished
        # by a rebuild, which reads these records.
        merge_pending_model_remap(team_session, team_name, old_name)
        # A request that names no pool leaves the team's pool as it is.
        leader.apply_session_model(model, old_name, pool=list(spec.model_pool) if spec.model_pool else None)
        await backend.db.member.clear_member_model_refs_for_model(team_name, old_name)
        clear_pending_model_remap(team_session, team_name)
        leader.persist_team_state()
        # Then the running agents. Only assignments are left, so this cannot
        # stop halfway.
        for agent, client in zip(replaced, clients):
            agent.apply_member_model(model, client=client)
        team_logger.info(
            "switch_model: team {} moved from model {!r} to {!r}; {} agent(s) replaced",
            team_name,
            old_name,
            _session_model_identity(model)[0],
            len(replaced),
        )
        return replaced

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
        agent = entry.agent
        try:
            shutdown_requested = await agent.is_shutdown_requested()
            if shutdown_requested or agent.lifecycle != "persistent":
                team_logger.info(
                    "finalize: stopping team {} session {} (shutdown_requested={}, lifecycle={})",
                    team_name,
                    session_id,
                    shutdown_requested,
                    agent.lifecycle,
                )
                await self._stop_monitor_event_bridge(entry)
                await agent.stop_coordination()
                await self._pool.remove(team_name)
            else:
                team_logger.info(
                    "finalize: pausing persistent team {} session {}",
                    team_name,
                    session_id,
                )
                await agent.pause_coordination()
                # Run boundary: the cache instance survives
                # the pause (the pool entry keeps the agent, and with it the
                # workspace manager + cache), so drop its resident values now
                # — the resumed run's first read-side ``get*`` re-reads the
                # md files the evolution party may have edited between runs.
                # No file IO here; pure dict clear.
                agent.invalidate_workspace_cache()
                entry.state = RuntimeState.PAUSED
        except Exception as exc:
            team_logger.warning(
                "Failed to finalize team {} on session {}: {}",
                team_name,
                session_id,
                exc,
            )

    async def run_organization_turn(
        self,
        *,
        team_name: str,
        session_id: str,
        inputs: object,
        on_payload=None,
        on_activated=None,
    ) -> bool:
        """Run one background leader turn for organization coordination.

        Only a paused leader can be resumed here. A leader already serving a
        user or executing another task is deliberately left alone; another
        organization member may claim the open task instead.
        """

        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None or entry.state is not RuntimeState.PAUSED:
            return False
        spec = entry.agent.spec
        if spec is None:
            return False

        activation: TeamRuntimeActivation | None = None
        ran_turn = False
        finalized = False
        try:
            activation = await self.activate(
                spec,
                session_id,
                inputs,
                preserve_conversation_mode=True,
            )
            if activation.action.kind in _REJECT_KINDS or activation.agent is None:
                return False
            ran_turn = True
            try:
                from openjiuwen.agent_teams.observability.setup import ensure_team_root

                run_context = inputs.get("run_context") if isinstance(inputs, dict) else None
                ensure_team_root(
                    team_name,
                    session_id=session_id,
                    run_context=run_context,
                    rotate=True,
                    isolated=True,
                )
            except Exception as exc:
                team_logger.debug("organization turn observability attach skipped: {}", exc)
            if callable(on_activated):
                await on_activated()
            stream = activation.agent.stream(inputs, session=activation.session)
            try:
                async for chunk in stream:
                    payload = getattr(chunk, "payload", None)
                    if callable(on_payload) and isinstance(payload, dict):
                        await on_payload(payload)
                    if isinstance(payload, dict) and payload.get("event_type") in {
                        "team.idle",
                        "team.completed",
                    }:
                        finalized = True
                        await self.finalize(team_name=team_name, session_id=session_id)
                        break
            finally:
                close = getattr(stream, "aclose", None)
                if callable(close):
                    await close()
            return True
        except Exception as exc:
            team_logger.warning(
                "organization background turn failed for team {} session {}: {}",
                team_name,
                session_id,
                exc,
            )
            return False
        finally:
            if ran_turn and activation is not None:
                try:
                    from openjiuwen.agent_teams.observability.setup import (
                        finalize_team_trace,
                        is_initialized,
                    )

                    if is_initialized():
                        finalize_team_trace(team_name, session_id=session_id)
                except Exception as exc:
                    team_logger.debug("organization turn observability finalize skipped: {}", exc)
                if not finalized:
                    await self.finalize(team_name=team_name, session_id=session_id)
                current = await self._resolve_entry(team_name=team_name, session_id=session_id)
                if current is not None:
                    await current.interact_gate.close_and_drain()
                await activation.session.post_run()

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
            MemberStatus.DORMANT,
            MemberStatus.ERROR,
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
          - SHUTDOWN_REQUESTED -> stop + mark the retire target (SHUTDOWN, or
            DORMANT when the member's lifetime policy says so, F_118).
          - otherwise -> pause + mark READY (next assignment can pick it up).

        When ``team_member`` is already in
        :data:`_MEMBER_FINALIZED_STATUSES` someone else has written the
        outcome (leader's ``_mark_live_teammates``, ``shutdown_self``, or a
        runtime failure reporter),
        so we only tear down the kernel and skip the status write entirely.
        """
        member = agent.team_member
        member_name = getattr(agent, "member_name", "?")
        try:

            async def _release_member_kvc() -> None:
                harness = getattr(getattr(agent, "resources", None), "harness", None)
                current_session = getattr(harness, "current_session", None)
                session = current_session() if callable(current_session) else None
                release_kvc = getattr(session, "release_kvc", None)
                if callable(release_kvc):
                    await release_kvc()

            # A member that retired itself (``shutdown_self``) says so in
            # memory. Trust that over the row: a wake may already have CAS'd
            # the row to RESTARTING, and reading that here would pause and
            # re-mark READY a runtime that must be torn down (F_118).
            retired = getattr(agent, "retired_status", None)
            if retired is not None:
                team_logger.info(
                    "finalize_member: team member {} retired itself ({}); closing kernel only",
                    member_name,
                    retired.value,
                )
                await agent.stop_coordination(on_quiesced=_release_member_kvc)
                return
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

            if already_finalized:
                # Another lifecycle owner already wrote the persisted outcome.
                # Just close the kernel without erasing STOPPED/PAUSED/ERROR.
                team_logger.info(
                    "finalize_member: team member {} already finalized (status={}); closing kernel only",
                    member_name,
                    current_status.value if current_status is not None else None,
                )
                if current_status in (MemberStatus.SHUTDOWN, MemberStatus.DORMANT):
                    await agent.stop_coordination(on_quiesced=_release_member_kvc)
                else:
                    await agent.stop_coordination()
                return
            if current_status == MemberStatus.SHUTDOWN_REQUESTED:
                target = await agent.resolve_retire_target()
                team_logger.info(
                    "finalize_member: retiring team member {} on request -> {}",
                    member_name,
                    target.value,
                )
                await agent.stop_coordination(on_quiesced=_release_member_kvc)
                if member is not None:
                    await member.update_status(target)
                return
            from openjiuwen.agent_teams.harness.team_harness import TeamHarness

            harness = getattr(getattr(agent, "resources", None), "harness", None)
            if isinstance(harness, TeamHarness) and harness.pending_approval_startup() is not None:
                # A targeted restart did not become live. The leader's recovery
                # task owns the claim and will release it after this teardown.
                await agent.stop_coordination()
                return

            team_logger.info(
                "finalize_member: pausing team member {}; marking READY for next assignment",
                member_name,
            )
            await agent.pause_coordination()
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
        if entry.state is not RuntimeState.PAUSED:
            # Idempotent no-op pause must not refresh the mark's TTL window.
            mark_cancellation_cause(session_id, CancellationCause.PAUSE)
        await entry.agent.pause_coordination()
        entry.state = RuntimeState.PAUSED
        team_logger.info("pause: team {} session {} paused", team_name, session_id)
        return True

    async def interact(
        self,
        payload: InteractPayload | str | InteractiveInput,
        *,
        team_name: str,
        session_id: str,
        run_context: RunContext | None = None,
    ) -> DeliverResult:
        """Route an interact payload through the active team's gate.

        ``payload`` accepts an ``InteractiveInput`` for pending leader
        interrupts, an :class:`InteractPayload` (one of
        ``GodViewMessage`` / ``OperatorMessage`` / ``HumanAgentMessage`` / ``GroupChatMessage``),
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

        if not isinstance(payload, InteractiveInput):
            try:
                external_event = (
                    payload
                    if isinstance(payload, ExternalTeamEvent)
                    else ExternalTeamEvent.from_wire(payload)
                )
            except ValueError:
                return DeliverResult.failure("invalid_external_event")
            if external_event is not None:
                return await self._route_external_team_event(entry, external_event)

            try:
                group_input = GroupChatMessage.from_wire(payload)
            except ValueError:
                return DeliverResult.failure("invalid_group_chat")
            if group_input is not None:
                payload = group_input

            backend = getattr(entry.agent, "team_backend", None)
            requested_mode = self._conversation_mode(payload)
            # An explicit GodViewMessage is a private leader wake (e.g. a scheduled
            # heartbeat), not a conversation turn, so it does not trip the mode
            # lock — same as ``deliver_organization_prompt``. Free-form strings
            # still do: they are user turns in the team conversation mode.
            if backend is not None and requested_mode is not None and not isinstance(payload, GodViewMessage):
                if getattr(backend, "conversation_mode", "team") != requested_mode:
                    return DeliverResult.failure("conversation_mode_mismatch")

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
                return await self._route_swarmflow_human_reply(entry, reply[0], reply[1], reply[2])

        if isinstance(payload, InteractiveInput):
            async def _attempt_interactive_input() -> DeliverResult:
                ticket = await entry.interact_gate.admit()
                if ticket is None:
                    return DeliverResult.failure("gate_closed")
                epoch_token, cancelled_pending_idle = _advance_stream_activity_epoch(entry.agent)
                try:
                    result = await _resume_interactive_input(entry.agent, payload, run_context=run_context)
                    if result.ok:
                        return _attach_activity_epoch(result, epoch_token)
                    return result
                finally:
                    if cancelled_pending_idle:
                        _reschedule_stream_idle_if_idle(entry.agent)
                    await entry.interact_gate.consume_done(ticket)

            return await _resume_interactive_input_when_ready(entry.agent, _attempt_interactive_input)

        ticket = await entry.interact_gate.admit()
        if ticket is None:
            return DeliverResult.failure("gate_closed")
        epoch_token, cancelled_pending_idle = (
            _advance_stream_activity_epoch(entry.agent)
            if _payloads_wake_team_activity(payloads)
            else (None, False)
        )
        try:
            # Strict-match ``@<member>`` recipients against the live
            # roster once we hold the ticket. Unknown mentions are not
            # routing directives — they fold back into a no-mention
            # message for the leader / avatar instead of silently
            # writing a bus message to a non-existent member.
            result = await self.dispatch_payloads(
                entry.agent,
                payloads,
                entry=entry,
                run_context=run_context,
            )
            if result.ok:
                return _attach_activity_epoch(result, epoch_token)
            return result
        finally:
            if cancelled_pending_idle:
                _reschedule_stream_idle_if_idle(entry.agent)
            await entry.interact_gate.consume_done(ticket)

    async def deliver_organization_prompt(
        self,
        query: str,
        *,
        team_name: str,
        session_id: str,
    ) -> DeliverResult:
        """Inject an organization wake into the leader already running this session.

        Organization coordination is not a user conversation-mode change. A
        group-chat session therefore keeps its current runtime instead of
        sending a team-mode ``interact`` that the mode lock must reject.
        """

        text = str(query or "").strip()
        if not text:
            return DeliverResult.failure("empty_organization_prompt")
        entry = await self._resolve_entry(team_name=team_name, session_id=session_id)
        if entry is None:
            return DeliverResult.failure("not_active")
        if entry.state is not RuntimeState.RUNNING:
            return DeliverResult.failure("not_running")
        ticket = await entry.interact_gate.admit()
        if ticket is None:
            return DeliverResult.failure("gate_closed")
        try:
            await entry.agent.deliver_input(text)
            return DeliverResult.success(None)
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
        prefix_length = len(prefix)
        rest = item.target[prefix_length:]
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
        topic = swarmflow_human_reply_topic(entry.current_session_id, entry.team_name, run_id)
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
        *,
        entry: Optional["ActiveTeam"] = None,
        run_context: RunContext | None = None,
    ) -> DeliverResult:
        """Resolve and dispatch interact payloads through the runtime router."""
        payloads = await TeamRuntimeManager._resolve_recipients(agent, payloads)

        last_result: DeliverResult = DeliverResult.success(None)
        for entry_payload in payloads:
            last_result = await TeamRuntimeManager._dispatch_payload(
                agent,
                entry_payload,
                entry=entry,
                run_context=run_context,
            )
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
    async def _dispatch_payload(
        agent: "TeamAgent",
        payload: InteractPayload,
        *,
        entry: Optional["ActiveTeam"] = None,
        run_context: RunContext | None = None,
    ) -> DeliverResult:
        backend = agent.team_backend
        if backend is None and not isinstance(payload, GodViewMessage):
            return DeliverResult.failure("no_team_backend")

        if isinstance(payload, GroupChatMessage):
            if getattr(backend, "conversation_mode", "team") != "group_chat":
                return DeliverResult.failure("conversation_mode_mismatch")
            from openjiuwen.agent_teams.group_chat.handler import deliver_group_message

            return await deliver_group_message(backend, payload)
        if isinstance(payload, GodViewMessage):
            # GodView is the explicit "talk straight to the leader's
            # DeepAgent" channel — no mention parsing here. Routing
            # decisions (``@<member>`` / ``# body`` / ``$<avatar>``)
            # live in ``parse_interact_str`` on the str-input boundary
            # and surface as concrete payload types of their own.
            async def _deliver_to_leader(body: str) -> None:
                """Deliver one input with its invocation-scoped context."""
                await agent.deliver_input(body, run_context=run_context)

            return await UserInbox.deliver_to_leader(_deliver_to_leader, payload.body)
        if isinstance(payload, OperatorMessage):
            inbox = UserInbox(backend.message_manager)
            if payload.target is None:
                # Start all UNSTARTED members before broadcasting
                # so they subscribe to the event bus before the
                # MessageEvent is published.
                await agent.auto_start_all()
                result = await inbox.broadcast(payload.body)
                return result
            # Start the targeted member before delivering the message
            # so it subscribes to the event bus before MessageEvent
            # is published. Startup failure does not prevent message
            # persistence — the message stays in DB for later consumption.
            await agent.auto_start_member(payload.target)
            result = await inbox.direct(payload.target, payload.body)
            return result
        if isinstance(payload, HumanAgentMessage):
            # Bare `$passive` input (no @target) would fall through to the
            # avatar-driving branch below — but a passive member HAS no
            # avatar to drive. Fail with a stable token instead; the
            # routing semantics of bare passive input belong to the
            # upcoming communication redesign (r1 decision, kept in r2).
            if payload.target is None and await backend.is_passive_human(payload.sender):
                return DeliverResult.failure("passive_member_no_avatar")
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
        if isinstance(payload, HumanAgentToolCall):
            return await TeamRuntimeManager._dispatch_tool_call(agent, payload, entry=entry)
        return DeliverResult.failure(f"unknown_payload:{type(payload).__name__}")

    @staticmethod
    async def _dispatch_tool_call(
        agent: "TeamAgent",
        payload: HumanAgentToolCall,
        *,
        entry: Optional["ActiveTeam"] = None,
    ) -> DeliverResult:
        """Execute one relayed tool call under a passive member's identity.

        The passthrough channel: the external protocol relays a tool call
        for a passive human member, and the runtime executes it verbatim
        with the same identity invariants an avatar's LLM-driven call
        enjoys. Avatars are refused — their LLM tool loop (plus the
        plan-mode approval chain) is the governed path, and an external
        relay would bypass it. Synchronous RPC semantics: the tool's
        result comes back on this ``DeliverResult`` (``output`` /
        ``data``), so the caller never needs a second round-trip.
        """
        from openjiuwen.agent_teams.interaction.passive_tool_executor import PassiveToolExecutor

        backend = agent.team_backend
        if backend is None:
            return DeliverResult.failure("no_team_backend")
        if not backend.hitt_enabled():
            return DeliverResult.failure("human_agent_not_enabled")

        human_names = await backend.human_agent_names()
        if payload.sender not in human_names:
            return DeliverResult.failure("unknown_human_agent")
        if not await backend.is_passive_human(payload.sender):
            return DeliverResult.failure("tool_passthrough_avatar_not_supported")
        if entry is None:
            return DeliverResult.failure("tool_passthrough_no_runtime")

        if entry.passive_tool_executor is None:
            language = getattr(agent.blueprint, "language", None) if getattr(agent, "blueprint", None) else None
            build_context = getattr(agent, "build_context", None)
            team_outputs_dir = (
                getattr(build_context, "team_outputs_dir", None) if build_context is not None else None
            )
            entry.passive_tool_executor = PassiveToolExecutor(
                backend,
                language=language or "cn",
                team_outputs_dir=team_outputs_dir,
            )
        executor = entry.passive_tool_executor

        output = await executor.execute(payload.sender, payload.tool_name, payload.tool_args)
        if not output.success:
            return DeliverResult.failure(output.error or "tool_failed")
        return DeliverResult.tool_success(
            output=executor.map_output(payload.tool_name, output),
            data=output.data,
        )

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
        # A failed shutdown is still a live, owned runtime. Preserve the entry
        # and propagate the failure so callers can retry instead of orphaning it.
        mark_cancellation_cause(session_id, CancellationCause.CANCEL)
        token = set_session_id(session_id)
        try:
            await self._stop_monitor_event_bridge(entry)
            if self._organization_runtime_manager is not None:
                await self._organization_runtime_manager.release_team(team_id=team_name, session_id=session_id)
            await entry.agent.stop_coordination()
        finally:
            reset_session_id(token)
        await self._pool.remove(team_name)
        team_logger.info(
            "stop_team: team {} session {} stopped and removed from pool",
            team_name,
            session_id,
        )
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
        from openjiuwen.agent_teams.group_chat.conversation import GroupConversationLog

        await asyncio.to_thread(GroupConversationLog.delete_registered, team_name)
        for session_id in session_ids:
            await db.drop_session_tables_by_id(session_id)
            if not await remove_session_worktrees(team_name, session_id):
                team_logger.warning("Failed to remove session worktrees for team={} session={}", team_name, session_id)
            # Reclaim the session's message/task spill files after the dynamic
            # tables are dropped so on-disk content does not outlive its rows.
            _remove_session_content_files(team_name, session_id)

        for session_id in session_ids:
            await checkpointer.release(session_id)

        deleted = await db.team.delete_team(team_name)
        if not deleted:
            team_logger.info("Team {} already absent from team_info during delete", team_name)

        # Block C: detach member links and release the team's dynamic real dirs
        # (``.agent_teams/<team>#<member>``) before removing ``team_home`` —
        # they live outside the team tree (siblings), so a bare rmtree of
        # ``team_dir`` would otherwise leave them and their ``.refs.json`` refs
        # behind, and a junction would be descended and delete shared contents.
        try:
            from openjiuwen.agent_teams.team_workspace.binder import MemberWorkspaceBinder

            MemberWorkspaceBinder().cleanup_team(team_name)
        except OSError as exc:
            team_logger.warning("Failed to clean member workspace links for {}: {}", team_name, exc)

        # Remove team filesystem directory (team_home) after database cleanup.
        # This covers the case where the caller has already stopped the runtime
        # (removing the pool entry) before calling delete_team, so we cannot
        # access TeamBackend._remove_cleanup_paths().
        team_dir = team_home(team_name)
        if team_dir.is_dir():
            try:
                await asyncio.to_thread(shutil.rmtree, str(team_dir))
                team_logger.info("Removed team directory: {}", team_dir)
            except Exception as exc:
                team_logger.warning("Failed to remove team directory {}: {}", team_dir, exc)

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
        from openjiuwen.agent_teams.group_chat.conversation import GroupConversationLog

        for team_name in release_info.team_names:
            await asyncio.to_thread(GroupConversationLog.delete_registered, team_name, session_id)
        await db.drop_session_tables_by_id(session_id)
        for team_name in release_info.team_names:
            if not await remove_session_worktrees(team_name, session_id):
                team_logger.warning("Failed to remove session worktrees for team={} session={}", team_name, session_id)
            # Reclaim the session's message/task spill files.
            _remove_session_content_files(team_name, session_id)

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

    @staticmethod
    async def _inspect_session(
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

    def _inject_extension_bus(self, spec: "TeamAgentSpec") -> None:
        """Seed the extension bus into the spec's build-context extras.

        The cold build paths (create / new-in-session / cold recover) all
        assemble the leader through the spec's build context, and the
        per-member derive copies carry extras into the rail factories — so
        one seed here reaches the policy rail of the freshly built runtime,
        including its native rebuilds. A spec without a build context (nor
        a seed to materialize one) stays unwired: its members run with the
        default policy.
        """
        bus = self._extension_bus
        if bus is None:
            return
        if spec.build_context is None:
            spec.materialize_build_context()
        build_context = spec.build_context
        extras = getattr(build_context, "extras", None)
        if isinstance(extras, dict):
            from openjiuwen.agent_teams.rails.team_context import TeamHandleKey

            extras[TeamHandleKey.EXTENSION_BUS] = bus

    async def _start_monitor_event_bridge(
        self,
        agent: "TeamAgent",
        team_name: str,
        session_id: str,
    ) -> "team_extensions.TeamMonitorEventBridge | None":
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

        bridge = TeamMonitorEventBridge(
            team_name=team_name,
            session_id=session_id,
            dispatcher=build_monitor_event_dispatcher(bus),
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

    @staticmethod
    async def _build_leader(spec: TeamAgentSpec, requested_mode: str | None) -> TeamAgent:
        if supports_member_preparation(getattr(spec, "build_context", None)):
            return await spec.build_async(conversation_mode="group_chat" if requested_mode == "group_chat" else "team")
        return spec.build(conversation_mode="group_chat") if requested_mode == "group_chat" else spec.build()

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
        requested_mode = self._conversation_mode(inputs)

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
            # The pause mark set by ``pause()`` is not consumed when resolved
            # and only expires via TTL. Drop it here so a post-resume internal
            # cancellation inside the TTL window is not misreported as user_pause.
            clear_cancellation_cause(team_session.get_session_id())
            await self._pre_run_with_inputs(team_session, inputs)
            # Same agent, same session: the conversation carries on, so the
            # leader is treated as restored like a cold recovery. The policy
            # rail clears this if the transcript turns out not to hold the
            # policy (a team the host built without a leader turn).
            backend = getattr(pool_entry.agent, "team_backend", None)
            if backend is not None:
                backend.mark_history_restored()
            pool_entry.state = RuntimeState.RUNNING
            await pool_entry.interact_gate.reset()
            return TeamRuntimeActivation(agent=pool_entry.agent, session=team_session, action=action)

        # Cold paths — no pool entry. ``activate`` has already torn down
        # any stale entry from a different session before reaching here.
        # A fresh runtime must not inherit a stale stop/pause mark left on
        # this session by the previous team: within the registry TTL it
        # would relabel the new team's internal failures as user actions.
        clear_cancellation_cause(session_id)
        if kind is RunActionKind.COLD_RECOVER:
            self._inject_extension_bus(spec)
            # Lazy import: TeamAgent's module pulls in heavy deps (rails,
            # prompts) that the rest of manager.py doesn't need at import time.
            from openjiuwen.agent_teams.agent.team_agent import TeamAgent

            # Recover only the leader here. Teammate recovery is a coordination
            # concern owned by the leader's ``coordination.start`` (which calls
            # ``recover_team`` once the leader's runtime is live); the activation
            # is always streamed right after, so spawning teammates eagerly here
            # would just rebuild the same members the coordination start spawns
            # — a redundant second restart per teammate every cold recover.
            if supports_member_preparation(getattr(spec, "build_context", None)) or getattr(
                spec, "build_context_seed", None,
            ):
                agent = await TeamAgent.recover_from_session_async(team_session, team_name, spec)
            else:
                agent = TeamAgent.recover_from_session(team_session, team_name, runtime_spec=spec)
            backend = agent.team_backend
            leader_name = agent.member_name
            if backend is None or leader_name is None:
                raise RuntimeError("Cold recovery requires a configured leader and team backend")
            if requested_mode is not None and backend.conversation_mode != requested_mode:
                raise ValueError("Team conversation mode cannot change within a session")
            await backend.db.initialize()
            await backend.db.member.reset_cold_recovery_execution_status(team_name, (leader_name,))
        elif kind is RunActionKind.NEW_TEAM_IN_SESSION:
            self._inject_extension_bus(spec)
            await self._pre_run_with_inputs(team_session, inputs)
            agent = await self._build_leader(spec, requested_mode)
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
            self._inject_extension_bus(spec)
            await self._pre_run_with_inputs(team_session, inputs)
            agent = await self._build_leader(spec, requested_mode)
            await self._flush_team_manifest(agent, team_session)
        else:
            raise RuntimeError(f"Unhandled RunActionKind: {kind!r}")

        # NEW_TEAM_IN_SESSION already created them via ``resume_for_new_session``;
        # CREATE / COLD_RECOVER only bind later in ``coordination.start``.
        if kind in (RunActionKind.CREATE, RunActionKind.COLD_RECOVER):
            await self._ensure_session_tables(agent, session_id)

        await self._pool.add(
            ActiveTeam(
                team_name=team_name,
                agent=agent,
                current_session_id=session_id,
                state=RuntimeState.RUNNING,
                monitor_event_bridge=await self._start_monitor_event_bridge(agent, team_name, session_id),
            )
        )
        return TeamRuntimeActivation(agent=agent, session=team_session, action=action)

    @staticmethod
    def _conversation_mode(inputs: object) -> str | None:
        query = inputs.get("query", inputs) if isinstance(inputs, dict) else inputs
        if GroupChatMessage.from_wire(query) is not None:
            return "group_chat"
        if isinstance(query, (str, dict, GodViewMessage, OperatorMessage, HumanAgentMessage)) and query:
            return "team"
        return None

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
    async def _ensure_session_tables(agent: "TeamAgent", session_id: str) -> None:
        """Create the per-session dynamic tables before the agent enters the pool.

        Pool membership plus the ``team.runtime_ready`` chunk is what lets
        embedders reach the backend (group roster sync -> ``build_team`` ->
        ``on_team_built``, history reads). The leader's ``bind_session`` only
        runs later in ``coordination.start``, so without this the session's
        ``team_task_*`` / ``team_message_*`` tables do not exist yet at that
        point. Idempotent: the later bind re-runs ``checkfirst`` creation.

        Raises:
            BaseError: When the tables cannot be created within the retry budget.
        """
        backend = getattr(agent, "team_backend", None)
        db = getattr(backend, "db", None)
        if db is None:
            return
        token = set_session_id(session_id)
        try:
            await db.initialize()
            tables_ready = await db.create_cur_session_tables()
        finally:
            reset_session_id(token)
        if tables_ready is False:
            raise_error(
                StatusCode.AGENT_TEAM_EXECUTION_ERROR,
                error_msg="team session database initialization failed",
            )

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


def _remove_session_content_files(team_name: str, session_id: str) -> None:
    """Reclaim a session's spill files.

    Called by ``delete_team`` / ``release_session`` right after
    ``drop_session_tables_by_id`` so the on-disk ``messages/`` and ``tasks/``
    directories do not outlive their dynamic tables. Best-effort — an IO
    failure logs a warning and never blocks session teardown.
    """
    try:
        from openjiuwen.agent_teams.team_workspace.session_file_store import SessionFileStore

        SessionFileStore().remove_session(
            team_name=team_name,
            session_id=session_id,
        )
    except (OSError, ValueError) as exc:  # best-effort cleanup
        team_logger.warning(
            "Failed to remove session content files team={} session={}: {}",
            team_name,
            session_id,
            exc,
        )
