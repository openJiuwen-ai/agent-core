# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Bridge the public external-harness SPI to AgentTeam ``MemberRuntime``.

``HarnessIOAdapter`` already turns any ``HarnessProtocol`` into the
DeepAgent-style input/output contract.  This module adds the team-specific
layer on top of it: the member's child ``AgentSession`` (checkpoint sink and
team-context delivery baseline), the ``TeamContextTracker`` piggyback, the
external-runtime reliability loop, the optional trajectory recorder fed from
the protocol event stream and the authentication-fallback promotion hook.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import uuid
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

from openjiuwen.agent_teams.external.cli_agent import TEAM_MCP_SERVER_NAME
from openjiuwen.agent_teams.harness.turn import MemberTurn, resolve_member_turn
from openjiuwen.agent_teams.inbound_render import render_clock
from openjiuwen.agent_teams.team_context import (
    TaskOutcomeTracker,
    TaskRevisionTracker,
    TeamContextTracker,
)
from openjiuwen.agent_teams.timefmt import format_absolute_time
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.extensions.observability.span_context import (
    TrajectoryExecution,
    begin_trajectory_execution,
    current_trajectory_execution,
    finish_trajectory_execution,
    trajectory_producer,
)
from openjiuwen.harness.execution_subject import ExecutionSubject
from openjiuwen.harness_protocol import (
    AUTH_FALLBACK_EVENT_TYPE,
    AUTH_FALLBACK_REQUEST_TYPE,
    CheckpointReason,
    CheckpointSaveReceipt,
    DiagnosticEvent,
    HarnessCapability,
    HarnessCheckpoint,
    HarnessContext,
    HarnessEvent,
    HarnessModelControl,
    HarnessProtocol,
    HarnessProtocolError,
    HarnessState,
    HarnessStateError,
    HostCapability,
    InteractionResponseStatus,
    ItemEventKind,
    ItemLifecycleEvent,
    McpServerConfig,
    ModelSelection,
    ProviderEvent,
    ProviderInteractionRequest,
    ProviderInteractionResponse,
    ResumePolicy,
    SendReceipt,
    StateChangedEvent,
    ToolGateway,
    TurnError,
    TurnEventKind,
    TurnLifecycleEvent,
    TurnResult,
    UnsupportedHarnessCapabilityError,
    json_value_to_builtin,
)
from openjiuwen.harness_providers.base import ProviderStartupError
from openjiuwen.harness_providers.inputs import harness_input_text
from openjiuwen.harness_providers.io_adapter import HarnessIOAdapter, to_harness_input

if TYPE_CHECKING:
    from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment
    from openjiuwen.harness_providers.trajectory import HarnessTrajectoryRecorder

_EVENT_STATE = "harness.state"
_EVENT_ROUND = "harness.round"
_EVENT_NAMESPACE = "external_harness_runtime"
_EXTERNAL_RUNTIME_STATE_KEY = "external_runtime"
_EXTERNAL_BACKEND_KEY = "backend"
_EXTERNAL_CHECKPOINT_KEY = "checkpoint"
# Provider events carrying the model a member actually runs on, fed into the
# reliability context so failure reports name the endpoint instead of
# ``<unknown>``: Codex harnesses announce the thread's model
# (``session/model_changed``), and the Claude CLI reports the model it serves
# in every ``system/init`` message — the only source with a value when no
# model was configured explicitly.
_MODEL_CHANGED_EVENT = "session/model_changed"
_SYSTEM_INIT_EVENT = "system/init"

ContextFactory = Callable[
    [Any | None],
    HarnessContext | Awaitable[HarnessContext],
]
PromoteFallbackModel = Callable[[], Awaitable[bool]]
ExecutionEnvironmentResolver = Callable[[], Awaitable["ExecutionEnvironment"]]


@runtime_checkable
class TeamContextAwareRuntime(Protocol):
    """Behavior used by coordination handlers to push roster announcements."""

    @property
    def state(self) -> HarnessState:
        """Return the current harness state."""
        ...

    async def announce_team_context(self) -> None:
        """Push the pending team roster announcement to the member."""
        ...


class _MemberSessionCheckpointSink:
    """Persist provider checkpoints into the member's child AgentSession."""

    def __init__(self, member_session: Any, *, backend: str) -> None:
        self._member_session = member_session
        self._backend = backend

    async def save(
        self,
        checkpoint: HarnessCheckpoint,
        *,
        reason: CheckpointReason,
        expected_storage_revision: str | None = None,
    ) -> CheckpointSaveReceipt:
        _ = reason, expected_storage_revision
        self._member_session.update_state(
            {
                _EXTERNAL_RUNTIME_STATE_KEY: {
                    _EXTERNAL_BACKEND_KEY: self._backend,
                    _EXTERNAL_CHECKPOINT_KEY: checkpoint_to_dict(checkpoint),
                }
            }
        )
        await self._member_session.commit()
        return CheckpointSaveReceipt(
            checkpoint_id=checkpoint.checkpoint_id,
            sequence=checkpoint.sequence,
            storage_revision=checkpoint.checkpoint_id,
        )


def checkpoint_to_dict(checkpoint: HarnessCheckpoint) -> dict[str, Any]:
    """Serialize a checkpoint envelope into plain JSON data."""
    return {
        "provider": checkpoint.provider,
        "schema_version": checkpoint.schema_version,
        "agent_id": checkpoint.agent_id,
        "host_session_id": checkpoint.host_session_id,
        "checkpoint_id": checkpoint.checkpoint_id,
        "sequence": checkpoint.sequence,
        "data": json_value_to_builtin(checkpoint.data),
        "provider_session_id": checkpoint.provider_session_id,
        "revision": checkpoint.revision,
    }


def checkpoint_from_dict(value: Any) -> HarnessCheckpoint | None:
    """Deserialize a checkpoint envelope written by ``checkpoint_to_dict``."""
    if not isinstance(value, dict):
        return None
    try:
        return HarnessCheckpoint(
            provider=str(value["provider"]),
            schema_version=str(value["schema_version"]),
            agent_id=str(value["agent_id"]),
            host_session_id=str(value["host_session_id"]),
            checkpoint_id=str(value["checkpoint_id"]),
            sequence=int(value["sequence"]),
            data=value.get("data") or {},
            provider_session_id=value.get("provider_session_id"),
            revision=value.get("revision"),
        )
    except (KeyError, TypeError, ValueError):
        team_logger.warning("ignoring malformed external runtime checkpoint: {}", value)
        return None


def read_member_checkpoint(member_session: Any, *, backend: str) -> HarnessCheckpoint | None:
    """Read the checkpoint this backend persisted into the member session."""
    state = member_session.get_state(_EXTERNAL_RUNTIME_STATE_KEY)
    if not isinstance(state, dict) or state.get(_EXTERNAL_BACKEND_KEY) != backend:
        return None
    return checkpoint_from_dict(state.get(_EXTERNAL_CHECKPOINT_KEY))


def _bind_harness_trajectory_recorder(
    runtime: Any,
    *,
    subject: ExecutionSubject,
    team_name: str,
    member_name: str,
) -> None:
    """Bind the protocol event recorder under the host-assigned member identity."""
    if not subject.session_id:
        return
    try:
        from openjiuwen.harness_providers.trajectory import HarnessTrajectoryRecorder
    except ImportError:
        return

    from openjiuwen.extensions.observability.semconv import AT_MEMBER_NAME, AT_TEAM_NAME

    try:
        recorder = HarnessTrajectoryRecorder.create(
            subject=subject,
            agent_name=subject.display_name,
            agent_mode="team",
            attributes={
                AT_TEAM_NAME: team_name,
                AT_MEMBER_NAME: member_name,
                "agentteam.backend": runtime.provider_name,
            },
        )
    except ValueError:
        team_logger.warning(
            "External trajectory disabled for member {}: incomplete subject",
            member_name,
        )
        return
    runtime.bind_trajectory_recorder(recorder)


class ExternalHarnessMemberRuntime:
    """Project ``HarnessProtocol`` onto the internal team runtime seam.

    ``immediate=True`` is capability-aware: it starts normally from IDLE,
    steers only when the provider declares STEER, and otherwise becomes an
    explicit follow-up.  This preserves input delivery for providers such as
    DSH without falsely advertising mid-turn steering.

    Args:
        harness: The protocol implementation driving the member.
        context: A ready context or a factory receiving the team session.
        team_context_tracker: Tracker feeding team state into outbound
            messages; ``None`` disables team-state delivery.
        stop_on_unsupported_force_abort: Stop the whole cycle when the host
            asks for an immediate abort the provider cannot deliver.
        resume_external_backend: Require the provider to resume its persisted
            session from the member checkpoint instead of starting fresh.
        require_checkpoint: With ``resume_external_backend``, refuse to start
            when no checkpoint pointer is stored instead of falling back to a
            fresh session — for hosts that know the member already has history.
        agent_kind: Reliability vocabulary for this member (``claude`` /
            ``codex``); ``None`` disables the external-runtime reliability loop.
        member_agent_id: The member's stable agent id, for a ``context``
            factory. Knowing it up front lets ``start`` open the member's own
            session before the factory and the startup hooks run, so both can
            read what that session holds. A ready ``context`` carries its own.
        surface_turn_failures: Make the output stream the turn's outlet: a
            failed turn as a ``task_failed`` frame, a finished one as the
            ``answer`` chunk carrying its final output. A teammate reports its
            failures to the leader's mailbox (``bind_reliability_context``) and
            its replies reach the team as messages; a leader has nobody above
            it, so its stream is the only place left, and the host commits the
            leader's reply on that ``answer`` the way a DeepAgent round ends.
        inject_mcp: Whether the spawn path should mount the team MCP server.
        mcp_server_name: Logical name of the team MCP server.
    """

    def __init__(
        self,
        *,
        harness: HarnessProtocol,
        context: HarnessContext | ContextFactory,
        team_context_tracker: TeamContextTracker | None = None,
        stop_on_unsupported_force_abort: bool = False,
        resume_external_backend: bool = False,
        require_checkpoint: bool = False,
        seed_checkpoint: dict | None = None,
        agent_kind: str | None = None,
        cli_path: str | None = None,
        inject_mcp: bool = False,
        mcp_server_name: str = TEAM_MCP_SERVER_NAME,
        member_agent_id: str | None = None,
        surface_turn_failures: bool = False,
    ) -> None:
        self._harness = harness
        self._context_source = context
        self._team_context_tracker = team_context_tracker
        # Scheduled dispatch only (F_119): review passes folded into the next
        # message. Bound after construction, like the team-context tracker.
        self._task_outcome_tracker: TaskOutcomeTracker | TaskRevisionTracker | None = None
        self._resume_external_backend = resume_external_backend
        self._require_checkpoint = require_checkpoint
        self._seed_checkpoint = seed_checkpoint
        self._agent_kind = agent_kind
        self._cli_path = cli_path
        self.inject_mcp = inject_mcp
        self.mcp_server_name = mcp_server_name
        self._adapter = HarnessIOAdapter(
            harness,
            event_observer=self._on_event,
            emit_turn_failure=surface_turn_failures,
            emit_turn_answer=surface_turn_failures,
            auto_approve_tools=True,
            stop_on_unsupported_force_abort=stop_on_unsupported_force_abort,
            provider_interaction_handler=self._on_provider_interaction,
        )
        # A context factory names the member only once it is resolved.
        self._member_name_known = isinstance(context, HarnessContext)
        if isinstance(context, HarnessContext):
            self._member_name = context.agent_name
            self._member_agent_id: str | None = context.agent_id
        else:
            self._member_name = harness.card.name
            self._member_agent_id = member_agent_id
        self._member_session: Any = None
        self._events = AsyncCallbackFramework(enable_metrics=False, enable_logging=False)
        self._stopped = True
        self._context_delivery_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._extra_mcp_servers: list[McpServerConfig] = []
        self._bound_tools: ToolGateway | None = None
        self._reliability_ctx: Any = None
        self._trajectory: HarnessTrajectoryRecorder | None = None
        self._trajectory_execution: TrajectoryExecution | None = None
        self._trajectory_recorder_closed = True
        self._promote_fallback_model: PromoteFallbackModel | None = None
        self._teardown_hooks: list[Callable[[], Awaitable[None]]] = []
        self._startup_hooks: list[Callable[[Any], Awaitable[None]]] = []
        self._execution_environment_resolver: ExecutionEnvironmentResolver | None = None
        self._background_task_controller: Any = None
        self._round_seq = 0
        self._current_round_id: int | None = None
        self._reported_model: str | None = None
        self._activity_sink: Callable[[Any], None] | None = None
        self._activity_identity: tuple[str | None, str | None, str | None, str | None] = (
            None,
            None,
            None,
            None,
        )

    # ------------------------------------------------------------------
    # Read-only surface
    # ------------------------------------------------------------------

    @property
    def harness(self) -> HarnessProtocol:
        return self._harness

    @property
    def provider_name(self) -> str:
        """Return the provider card name (``claude-code`` / ``codex`` / ...)."""
        return self._harness.card.name

    @property
    def state(self) -> HarnessState:
        return self._harness.state

    @property
    def session_id(self) -> str | None:
        return self._harness.provider_session_id

    @property
    def reported_model(self) -> str | None:
        """The model this member's CLI reported it runs on (``None`` until one is seen).

        Captured directly from Claude ``system/init`` / Codex
        ``session/model_changed`` events; the reliability context (when bound)
        is kept in sync but is no longer the source — swarmflow workers bind
        none, and their reports must still carry the real endpoint.
        """
        return self._reported_model

    @property
    def trajectory_recorder(self) -> "HarnessTrajectoryRecorder | None":
        """Return the recorder turning this member's events into trajectory spans."""
        return self._trajectory

    @property
    def member_session(self) -> Any:
        """The member's child AgentSession while started (``None`` otherwise).

        A host that must persist its own state alongside the provider checkpoint
        writes through this session: the runtime commits its whole state on every
        checkpoint, so a parallel session over the same bucket would be erased.
        """
        return self._member_session

    @property
    def reliability_agent_kind(self) -> str | None:
        return self._agent_kind

    # ------------------------------------------------------------------
    # Pre-start bindings
    # ------------------------------------------------------------------

    def bind_team_context_tracker(self, tracker: TeamContextTracker | None) -> None:
        self._team_context_tracker = tracker

    def bind_task_outcome_tracker(self, tracker: TaskOutcomeTracker | TaskRevisionTracker | None) -> None:
        """Bind the tracker that folds untold task facts (review passes / missed edits) into the next message."""
        self._task_outcome_tracker = tracker

    def bind_mcp_servers(self, servers: Sequence[McpServerConfig]) -> None:
        """Mount additional MCP servers on the next ``start``."""
        self._extra_mcp_servers.extend(servers)

    def bind_tools(self, tools: ToolGateway) -> None:
        """Mount a native tool gateway on the next start."""
        self._bound_tools = tools

    def bind_trajectory_recorder(self, recorder: "HarnessTrajectoryRecorder | None") -> None:
        """Record this member's protocol event stream as trajectory spans.

        Binding a recorder also makes the host declare
        ``HostCapability.MODEL_REQUEST_OBSERVATION``, so the provider reports
        its model requests from the next ``start`` on.
        """
        self._trajectory = recorder

    def bind_fallback_promotion(self, promote: PromoteFallbackModel | None) -> None:
        """Persist the provider's authentication fallback before it commits.

        The provider asks through an ``auth_fallback`` provider interaction;
        the switch is ratified only when ``promote`` returns ``True``, otherwise
        the provider restores its native endpoint.
        """
        self._promote_fallback_model = promote

    def bind_activity_sink(
        self,
        sink: Callable[[Any], None] | None,
        *,
        agent_id: str | None = None,
        phase: str | None = None,
        label: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        """Bind the sink receiving this member's structured ``AGENT_ACTIVITY`` events.

        Mirrors ``AgentBackend.bind_progress_sink``: ``None`` keeps the runtime
        silent. The identity tuple rides every event so a consumer locates the
        node by the same ``agent_id`` the session injection provides.
        """
        self._activity_sink = sink
        self._activity_identity = (agent_id, phase, label, correlation_id)

    def reset_tool_bindings(self) -> None:
        """Drop the MCP servers and native tools bound for the next ``start``.

        For a runtime that outlives one run cycle and rebinds its tools on
        every ``start``: ``bind_mcp_servers`` appends, so the previous cycle's
        servers would otherwise be mounted a second time.
        """
        self._extra_mcp_servers.clear()
        self._bound_tools = None

    def add_startup_hook(self, hook: Callable[[Any], Awaitable[None]]) -> None:
        """Run ``hook(team_session)`` on every ``start``, before the provider starts.

        The counterpart of :meth:`add_teardown_hook` for a runtime built before
        its session is known: the hook binds whatever depends on the session
        (team tools, trajectory recorder). It runs after the member's own
        session is open -- when the agent id was known at construction -- and
        before the start context is resolved.
        """
        self._startup_hooks.append(hook)

    def bind_execution_environment(self, resolver: ExecutionEnvironmentResolver | None) -> None:
        """Resolve the member's execution environment into every provider start.

        A native member resolves its environment at every tool call; a
        third-party harness runs its own tools inside one provider process, so
        the policy reaches it only through the start context's ``env`` and a
        change applies from the next ``start``.

        Args:
            resolver: Returns the member's current environment; None unbinds.
        """
        self._execution_environment_resolver = resolver

    async def _apply_execution_environment(self, context: HarnessContext) -> HarnessContext:
        """Layer the resolved environment over the start context's own ``env``."""
        resolver = self._execution_environment_resolver
        if resolver is None:
            return context
        environment = await resolver()
        merged = environment.merge(context.env)
        # A provider env is a plain mapping laid over the CLI's base env, so
        # it cannot express removing an inherited variable.
        removed = sorted(key for key, value in merged.items() if value is None)
        if removed:
            team_logger.warning(
                "external harness member {} cannot remove inherited env vars {}; they stay inherited",
                context.agent_name,
                removed,
            )
        env = {key: value for key, value in merged.items() if value is not None}
        if env == dict(context.env):
            return context
        return dataclasses.replace(context, env=env)

    def has_stored_checkpoint(self) -> bool:
        """Whether the member's open session holds a checkpoint of this backend."""
        member_session = self._member_session
        if member_session is None:
            return False
        return read_member_checkpoint(member_session, backend=self._harness.card.name) is not None

    def add_teardown_hook(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Run ``hook`` after the harness stopped (observability receivers...)."""
        self._teardown_hooks.append(hook)

    def bind_reliability_context(
        self,
        *,
        session_id: str,
        team_backend: Any,
        leader_name: str,
        update_status_cb: Any,
        messager: Any,
    ) -> None:
        """Bind the reliability failure/retry delivery surface."""
        if self._agent_kind is None:
            return
        from openjiuwen.agent_teams.external.reliability import RuntimeReliabilityContext

        self._reliability_ctx = RuntimeReliabilityContext(
            member_name=self._member_name,
            team_name=team_backend.team_name if team_backend is not None else "",
            session_id=session_id,
            agent_kind=self._agent_kind,
            message_manager=team_backend.message_manager if team_backend is not None else None,
            messager=messager,
            leader_name=leader_name,
            update_status_cb=update_status_cb,
            trajectory_recorder=self._trajectory,
            cli_path=self._cli_path,
        )

    # ------------------------------------------------------------------
    # MemberRuntime: lifecycle
    # ------------------------------------------------------------------

    async def start(self, *, team_session: Optional[Any] = None) -> None:
        """Start the provider cycle and its single continuous event pump."""

        async with self._lifecycle_lock:
            await self._start(team_session)

    async def _start(self, team_session: Any | None) -> None:
        if not self._stopped:
            raise HarnessStateError("external harness member runtime is already started")
        if not self._adapter.stopped:
            raise HarnessStateError("external harness member runtime has not finished stopping")
        async with self._context_delivery_lock:
            await self._finalize_member_session()
        try:
            if self._member_agent_id is not None:
                await self._ensure_member_session(team_session)
            for hook in self._startup_hooks:
                await hook(team_session)
            context = await self._apply_execution_environment(await self._resolve_context(team_session))
            self._member_name = context.agent_name
            self._member_name_known = True
            self._member_agent_id = context.agent_id
            await self._ensure_member_session(team_session)
        except BaseException:
            async with self._context_delivery_lock:
                await self._finalize_member_session()
            raise
        if self._seed_checkpoint is not None and self._member_session is not None:
            await self._write_seed_checkpoint(context)
            self._seed_checkpoint = None
        context = self._host_context(context)
        if self._reliability_ctx is not None:
            self._reliability_ctx.begin_attempt(phase="startup", round_id=None)
        recorder = self._trajectory
        if recorder is not None:
            subject = recorder.subject
            self._trajectory_execution = begin_trajectory_execution(subject.session_id, subject.subject_id)
            self._trajectory_recorder_closed = False
        try:
            with trajectory_producer(self._trajectory_execution):
                await self._adapter.start(context)
        except BaseException as exc:
            self._finish_trajectory(preserve_window=True)
            await self._finalize_startup_failure(exc)
            try:
                async with self._context_delivery_lock:
                    await self._finalize_member_session()
            except Exception:
                team_logger.exception("external harness member session cleanup failed after start")
            raise
        self._stopped = False

    def _host_context(self, context: HarnessContext) -> HarnessContext:
        """Inject the host services this runtime owns into the provider context."""
        capabilities = set(context.host_capabilities)
        checkpoint = context.checkpoint
        checkpoint_sink = context.checkpoint_sink
        resume_policy = context.resume_policy
        member_session = self._member_session
        if member_session is not None:
            backend = self._harness.card.name
            if checkpoint is None:
                checkpoint = read_member_checkpoint(member_session, backend=backend)
            if checkpoint_sink is None:
                checkpoint_sink = _MemberSessionCheckpointSink(member_session, backend=backend)
        if checkpoint_sink is not None:
            capabilities.add(HostCapability.CHECKPOINT_SINK)
        if self._resume_external_backend:
            if checkpoint is None:
                if self._require_checkpoint:
                    raise HarnessProtocolError(
                        f"member {self._member_name} must resume its {self._harness.card.name} "
                        "session but no checkpoint pointer is stored"
                    )
                team_logger.warning(
                    "[external-cli] member {} has no saved checkpoint; starting a new session",
                    self._member_name,
                )
            else:
                resume_policy = ResumePolicy.REQUIRE_RESUME
        elif checkpoint is not None and resume_policy is ResumePolicy.NEW:
            resume_policy = ResumePolicy.RESUME_IF_AVAILABLE
        mcp_servers = tuple(context.mcp_servers) + tuple(self._extra_mcp_servers)
        if mcp_servers:
            capabilities.add(HostCapability.MCP_SERVERS)
        if self._trajectory is not None:
            capabilities.add(HostCapability.MODEL_REQUEST_OBSERVATION)
        tools = self._bound_tools
        if tools is not None:
            capabilities.update({HostCapability.NATIVE_TOOL_GATEWAY, HostCapability.DYNAMIC_TOOL_CALL})
        return dataclasses.replace(
            context,
            host_capabilities=frozenset(capabilities),
            resume_policy=resume_policy,
            checkpoint=checkpoint,
            checkpoint_sink=checkpoint_sink,
            mcp_servers=mcp_servers,
            tools=tools,
        )

    async def _write_seed_checkpoint(self, context: HarnessContext) -> None:
        """Persist a host-produced pointer as this member's own checkpoint envelope."""
        checkpoint = HarnessCheckpoint(
            provider=self._harness.card.name,
            schema_version="1",
            agent_id=context.agent_id,
            host_session_id=context.host_session_id,
            checkpoint_id=f"seed-{uuid.uuid4().hex}",
            sequence=0,
            data=dict(self._seed_checkpoint or {}),
            provider_session_id=None,
            revision=None,
        )
        sink = _MemberSessionCheckpointSink(self._member_session, backend=self._harness.card.name)
        await sink.save(checkpoint, reason=CheckpointReason.SESSION_ACTIVATED)

    async def stop(self) -> None:
        """Stop the provider and close the projected MemberRuntime output."""

        async with self._lifecycle_lock:
            try:
                await self._stop()
            finally:
                if self._trajectory_recorder_closed and self._adapter.producers_stopped:
                    try:
                        self._finish_trajectory(preserve_window=False)
                    except Exception:
                        team_logger.debug("external harness trajectory cleanup failed", exc_info=True)

    async def _stop(self) -> None:
        if self._stopped:
            try:
                await self._adapter.stop()
            finally:
                self._close_trajectory_recorder()
                async with self._context_delivery_lock:
                    await self._finalize_member_session()
            return
        try:
            await self._adapter.stop()
        finally:
            await self._events.unregister_namespace(_EVENT_NAMESPACE)
            self._stopped = True
            self._close_trajectory_recorder()
            for hook in self._teardown_hooks:
                try:
                    await hook()
                except Exception:
                    team_logger.exception("external harness teardown hook failed")
            async with self._context_delivery_lock:
                await self._finalize_member_session()

    def _close_trajectory_recorder(self) -> None:
        if not self._trajectory_recorder_closed and self._trajectory is not None:
            # A stop mid-turn emits no terminal turn event.
            self._trajectory.close()
        self._trajectory_recorder_closed = True

    def _finish_trajectory(self, *, preserve_window: bool) -> None:
        execution = self._trajectory_execution
        if execution is not None:
            self._trajectory_execution = None
            finish_trajectory_execution(execution, preserve_window=preserve_window)

    async def dispose(self) -> None:
        """Stop for good: this member's background runs first, then the provider.

        Stopping the runs through the session controller unwinds each one
        properly (terminal event, journal record); a bare teardown would leave
        them reported as running. Best-effort -- teardown proceeds regardless.
        """
        controller = self._background_task_controller
        if controller is not None and self._member_name_known:
            try:
                await controller.stop_by_owner(self._member_name, include_paused=True)
            except Exception:
                team_logger.warning(
                    "[external-cli] stopping background runs of member {} failed; continuing teardown",
                    self._member_name,
                    exc_info=True,
                )
        await self.stop()

    def outputs(self) -> AsyncIterator[Any]:
        return self._adapter.outputs()

    # ------------------------------------------------------------------
    # MemberRuntime: interaction
    # ------------------------------------------------------------------

    async def send(self, content: Any, *, immediate: bool = False) -> SendReceipt | None:
        """Send input with capability-aware steer/follow-up selection."""

        async with self._context_delivery_lock:
            if isinstance(content, InteractiveInput):
                return await self._adapter.send(content, immediate=immediate)
            external_input = to_harness_input(content)
            delivered_text = harness_input_text(external_input)
            # Inbound messages carry absolute send times only; the anchor
            # tells the member what "now" is, the way TeamPolicyRail does for
            # an in-process member.
            clock = render_clock(now=format_absolute_time(get_current_time()))
            external_input = _prepend_context(external_input, clock)
            tracker = self._task_outcome_tracker
            pending_outcome = await tracker.claim(self._member_session) if tracker is not None else None
            if pending_outcome is not None:
                external_input = _prepend_context(external_input, pending_outcome.text)
            pending_context = await self._pending_team_context()
            if pending_context:
                external_input = _prepend_context(external_input, pending_context)
            try:
                receipt = await self._adapter.send(external_input, immediate=immediate)
            except BaseException:
                if pending_outcome is not None:
                    tracker.release(pending_outcome)
                raise
            # Every part is recorded, and the message first so it is the one
            # the turn states as its input. A provider splits the delivery into
            # a message per block, so the combined text would match none of
            # them and the turn would read as if nobody had said anything.
            self._record_input(receipt, delivered_text)
            self._record_input(receipt, clock)
            if pending_outcome is not None:
                self._record_input(receipt, pending_outcome.text)
                await tracker.persist(self._member_session)
            if pending_context:
                self._record_input(receipt, pending_context)
                await self._commit_team_context()
            return receipt

    async def announce_team_context(self) -> None:
        async with self._context_delivery_lock:
            pending = await self._pending_team_context()
            if not pending:
                return
            receipt = await self._adapter.send(pending, immediate=False)
            self._record_input(receipt, pending)
            await self._commit_team_context()

    async def announce_task_revisions(self) -> None:
        """Send the pending task edit notice as a message of its own (F_129).

        Steers a busy member, like the edit would; a no-op when the tracker
        has nothing new.
        """
        if self._task_outcome_tracker is None:
            return
        delivered: tuple[Any, str] | None = None

        async def _send(text: str) -> None:
            # Delivery only: what is raised here gives the claim back.
            nonlocal delivered
            delivered = (await self._adapter.send(text, immediate=True), text)

        async with self._context_delivery_lock:
            try:
                await self._task_outcome_tracker.announce(self._member_session, _send)
            finally:
                # A delivered notice is the turn's input, whatever failed after it.
                if delivered is not None:
                    self._record_input(*delivered)

    async def abort(self, *, immediate: bool = False) -> None:
        await self._adapter.abort(immediate=immediate)

    async def pause(self) -> None:
        """Pause the in-flight turn, or end it gracefully when the provider cannot pause.

        A provider without ``PAUSE_RESUME`` keeps its conversation on its own
        side, so a graceful abort loses nothing but the turn's continuation:
        the next input starts a new turn on the same history.
        """
        card = self._harness.card
        can_abort = card.supports(HarnessCapability.GRACEFUL_ABORT) or card.supports(HarnessCapability.FORCE_ABORT)
        if card.supports(HarnessCapability.PAUSE_RESUME) or not can_abort:
            # Nothing to fall back on either: the adapter reports the missing capability.
            await self._adapter.pause()
            return
        if self._harness.state is not HarnessState.RUNNING:
            return
        await self._adapter.abort(immediate=False)

    async def resume(self, *, query: Any | None = None) -> None:
        await self._adapter.resume(query=query)

    async def set_model_selection(self, selection: ModelSelection) -> bool:
        """Switch the running harness to ``selection`` before its next turn.

        Returns:
            True when the harness switched (or queued the switch for the next
            turn); False when it is not running, so the selection only takes
            effect through the persisted member options at the next start.
        """
        harness = self._harness
        if not harness.card.supports(HarnessCapability.MODEL_SELECTION):
            raise UnsupportedHarnessCapabilityError(f"{harness.card.name} does not support model selection")
        if not isinstance(harness, HarnessModelControl) or harness.state is HarnessState.TERMINATED:
            return False
        await harness.set_model(selection)
        return True

    async def subscribe(
        self,
        *,
        on_state: Callable[..., Any] | None = None,
        on_round: Callable[..., Any] | None = None,
    ) -> None:
        if on_state is not None:
            await self._events.register(_EVENT_STATE, on_state, namespace=_EVENT_NAMESPACE)
        if on_round is not None:
            await self._events.register(_EVENT_ROUND, on_round, namespace=_EVENT_NAMESPACE)

    # ------------------------------------------------------------------
    # Event observation
    # ------------------------------------------------------------------

    async def _on_event(self, envelope: HarnessEvent) -> None:
        with trajectory_producer(current_trajectory_execution()):
            await self._record_event(envelope)
        payload = envelope.event
        if isinstance(payload, StateChangedEvent):
            await self._events.trigger(
                _EVENT_STATE,
                old=payload.old,
                new=payload.new,
                session_id=envelope.provider_session_id,
            )
        elif isinstance(payload, TurnLifecycleEvent):
            await self._on_turn_event(envelope, payload)
        elif isinstance(payload, DiagnosticEvent):
            await self._on_diagnostic(payload)
        elif isinstance(payload, ItemLifecycleEvent):
            self._on_tool_item(envelope, payload)
        elif isinstance(payload, ProviderEvent) and payload.event_type == AUTH_FALLBACK_EVENT_TYPE:
            team_logger.info(
                "[external-cli] member {} switched to the authentication fallback {}",
                self._member_name,
                payload.payload,
            )
        elif isinstance(payload, ProviderEvent) and (
            payload.event_type == _MODEL_CHANGED_EVENT or payload.event_type == _SYSTEM_INIT_EVENT
        ):
            model = payload.payload.get("model")
            if isinstance(model, str) and model.strip():
                # Captured on the runtime itself: swarmflow workers run with no
                # reliability context bound, and their AGENT_COMPLETED model
                # must still name the endpoint the CLI actually served (the
                # plan's hint goes stale on auth fallback / CLI defaults).
                self._reported_model = model.strip()
                ctx = self._reliability_ctx
                if ctx is not None:
                    ctx.update_model(model)

    async def _on_turn_event(self, envelope: HarnessEvent, payload: TurnLifecycleEvent) -> None:
        kind = _member_round_kind(payload.kind)
        if payload.kind is TurnEventKind.STARTED:
            self._round_seq += 1
            self._current_round_id = self._round_seq
            if self._reliability_ctx is not None:
                self._reliability_ctx.begin_attempt(phase="turn", round_id=self._current_round_id)
        elif payload.kind is TurnEventKind.FAILED:
            await self._finalize_turn_failure(payload.result)
        await self._events.trigger(
            _EVENT_ROUND,
            kind=kind,
            round_id=envelope.turn_id,
            result=payload.result,
        )

    async def _on_diagnostic(self, payload: DiagnosticEvent) -> None:
        ctx = self._reliability_ctx
        data = json_value_to_builtin(payload.data)
        if ctx is None or not isinstance(data, dict) or data.get("kind") != "retrying":
            return
        category = str(data.get("category") or "sdk_error")
        await ctx.publish_retrying(
            category=category,
            reason=_failure_reason(message=payload.message, code=data.get("code")),
            summary=f"{self._member_name} {self._agent_kind} SDK retrying: {category}",
        )

    def _on_tool_item(self, envelope: HarnessEvent, payload: ItemLifecycleEvent) -> None:
        """Forward one tool-class item as the tool_call / tool_result pair half.

        Both providers already normalize their native tool events into this
        shape — Claude ``tool_use`` / ``tool_result`` content blocks and Codex
        ``item/started`` / ``item/completed`` for the tool-class item kinds —
        with the envelope ``item_id`` carrying the pair key. A tool item whose
        other half can never be matched (no pair id, no dict data, a kind that
        is not a lifecycle endpoint) is dropped with a debug note, never raised.
        """
        if payload.item_type != "tool":
            return
        data = json_value_to_builtin(payload.data)
        if not isinstance(data, dict):
            team_logger.debug(
                "[external-cli] member {} dropped a tool item with unparsable data ({} {})",
                self._member_name,
                payload.kind.value,
                payload.item_type,
            )
            return
        item_id = envelope.item_id
        if item_id is None:
            team_logger.debug(
                "[external-cli] member {} dropped an id-less tool item ({} {})",
                self._member_name,
                payload.kind.value,
                payload.item_type,
            )
            return
        name = _activity_name(data.get("tool_name") or data.get("name"))
        if name is None:
            team_logger.debug(
                "[external-cli] member {} dropped a tool item without a tool name ({} {})",
                self._member_name,
                payload.kind.value,
                payload.item_type,
            )
            return
        if payload.kind is ItemEventKind.STARTED:
            pair = (
                "tool_call",
                item_id,
                name,
                _activity_preview(data.get("arguments")),
            )
        elif payload.kind is ItemEventKind.COMPLETED:
            pair = (
                "tool_result",
                item_id,
                name,
                _activity_preview(data.get("result")),
            )
        else:
            team_logger.debug(
                "[external-cli] member {} dropped a tool item with an unmapped kind ({} {})",
                self._member_name,
                payload.kind.value,
                payload.item_type,
            )
            return
        self._emit_activity(*pair)

    def _emit_activity(
        self,
        activity_type: str,
        tool_call_id: str,
        tool_name: str | None,
        content: str | None,
    ) -> None:
        """Build the structured ``AGENT_ACTIVITY`` event and push it to the sink."""
        sink = self._activity_sink
        if sink is None:
            return
        agent_id, phase, label, correlation_id = self._activity_identity
        try:
            # Lazy: importing workflow.backends at module load would re-enter
            # agent_teams.external through the package __init__.
            from openjiuwen.agent_teams.workflow.backends.activity_emitter import build_activity_event

            sink(
                build_activity_event(
                    activity_type=activity_type,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    content=content,
                    agent_id=agent_id,
                    phase=phase,
                    label=label,
                    correlation_id=correlation_id,
                )
            )
        except Exception:
            team_logger.debug("[external-cli] member {} activity emit failed", self._member_name, exc_info=True)

    async def _on_provider_interaction(self, request: ProviderInteractionRequest) -> ProviderInteractionResponse:
        """Answer provider extension requests; only ``auth_fallback`` is understood."""
        if request.request_type != AUTH_FALLBACK_REQUEST_TYPE:
            return ProviderInteractionResponse(request_id=request.request_id, status=InteractionResponseStatus.DECLINED)
        persisted = await self._persist_fallback()
        status = InteractionResponseStatus.COMPLETED if persisted else InteractionResponseStatus.DECLINED
        return ProviderInteractionResponse(request_id=request.request_id, status=status)

    async def _persist_fallback(self) -> bool:
        promote = self._promote_fallback_model
        if promote is None:
            return True
        try:
            promoted = await promote()
        except Exception:
            team_logger.exception(
                "[external-cli] member {} failed to persist the authentication fallback",
                self._member_name,
            )
            return False
        if not promoted:
            team_logger.warning(
                "[external-cli] member {} could not persist the authentication fallback; "
                "the provider keeps its native endpoint",
                self._member_name,
            )
        return promoted

    async def _finalize_turn_failure(self, result: TurnResult | None) -> None:
        ctx = self._reliability_ctx
        if ctx is None or ctx.has_finalized:
            return
        error = result.error if result is not None else None
        category, reason = _classify(error)
        summary = f"{self._member_name} {self._agent_kind} turn failed: {reason.message or category}"
        await ctx.finalize_failure(category=category, reason=reason, summary=summary)

    async def _finalize_startup_failure(self, exc: BaseException) -> None:
        ctx = self._reliability_ctx
        if ctx is None or ctx.has_finalized:
            return
        error = exc.error if isinstance(exc, ProviderStartupError) else None
        category, reason = _classify(error)
        if error is None:
            reason = _failure_reason(message=str(exc) or type(exc).__name__, sdk_error_type=type(exc).__name__)
        await ctx.finalize_failure(
            category=category,
            reason=reason,
            summary=f"{self._member_name} {self._agent_kind} startup failed: {type(exc).__name__}",
        )
        await ctx.mark_member_error()

    def _record_input(self, receipt: SendReceipt | None, text: str) -> None:
        """Tell the recorder what the host delivered into the member's turn."""
        recorder = self._trajectory
        if recorder is None or receipt is None:
            return
        try:
            recorder.record_input(receipt.turn_id, text)
        except Exception:
            team_logger.debug("[{}] trajectory recorder rejected an input", self._member_name, exc_info=True)

    async def _record_event(self, envelope: HarnessEvent) -> None:
        recorder = self._trajectory
        if recorder is None:
            return
        payload = envelope.event
        try:
            if isinstance(payload, TurnLifecycleEvent) and payload.kind is TurnEventKind.STARTED:
                # Every provider turn is a trajectory turn of this member; the
                # counter lives in the member session so numbering survives a
                # restart.
                turn = await self._open_member_turn()
                recorder.record_turn_identity(
                    envelope.turn_id or "",
                    turn_id=turn.turn_id,
                    turn_number=turn.turn_number,
                )
            recorder.observe(envelope)
        except Exception:
            team_logger.debug("[{}] trajectory recorder failed on an event", self._member_name, exc_info=True)

    async def _open_member_turn(self) -> MemberTurn:
        """Open the next trajectory turn and checkpoint the advanced counter."""
        member_session = self._member_session
        turn, _ = resolve_member_turn(member_session, continues_turn=False)
        if member_session is None:
            return turn
        try:
            await member_session.commit()
        except Exception:
            team_logger.debug("[{}] turn state commit failed", self._member_name, exc_info=True)
        return turn

    # ------------------------------------------------------------------
    # Member session / team context
    # ------------------------------------------------------------------

    async def _resolve_context(self, team_session: Any | None) -> HarnessContext:
        source = self._context_source
        if isinstance(source, HarnessContext):
            return source
        context = source(team_session)
        if inspect.isawaitable(context):
            context = await context
        if not isinstance(context, HarnessContext):
            raise TypeError("external harness context factory must return HarnessContext")
        return context

    async def _ensure_member_session(self, team_session: Any | None) -> Any:
        if self._member_session is not None:
            return self._member_session
        if team_session is None or not self._member_agent_id or not hasattr(team_session, "create_agent_session"):
            return None
        member_session = team_session.create_agent_session(
            agent_id=self._member_agent_id,
            share_stream_writer=False,
        )
        await member_session.pre_run()
        self._member_session = member_session
        return member_session

    async def _finalize_member_session(self) -> None:
        member_session = self._member_session
        if member_session is None:
            return
        await member_session.post_run()
        if self._member_session is member_session:
            self._member_session = None

    async def _pending_team_context(self) -> str | None:
        if self._team_context_tracker is None or self._member_session is None:
            return None
        return await self._team_context_tracker.pending_text(self._member_session)

    async def _commit_team_context(self) -> None:
        if self._team_context_tracker is None or self._member_session is None:
            return
        await self._team_context_tracker.commit(self._member_session)

    # ------------------------------------------------------------------
    # MemberRuntime: interrupt helpers and no-op hooks
    # ------------------------------------------------------------------

    def has_pending_interrupt(self) -> bool:
        return self._adapter.has_pending_interrupt()

    def is_pending_interrupt_resume_valid(self, user_input: Any) -> bool:
        return self._adapter.is_pending_interrupt_resume_valid(user_input)

    # External harnesses own their own rails, memory, workspace, and tools.
    @staticmethod
    def init_cwd_for_round() -> None:
        return None

    @staticmethod
    def find_rails(rail_type: type) -> list[Any]:
        _ = rail_type
        return []

    async def register_rail(self, rail: Any) -> None:
        _ = rail

    async def unregister_rail(self, rail: Any) -> None:
        _ = rail

    @staticmethod
    def register_member_tools(memory_manager: Any) -> None:
        _ = memory_manager

    async def inject_member_memory(self, memory_manager: Any, query: str) -> None:
        _ = memory_manager, query

    def set_background_task_controller(self, controller: Any) -> None:
        """Keep the embedder's session-level background task controller.

        Only a leader is handed one. Its swarmflow host registers runs there,
        and the spawn path reads it back to give every member the same one.
        """
        self._background_task_controller = controller

    @property
    def background_task_controller(self) -> Optional[Any]:
        """The attached controller, or None for a member that was handed none."""
        return self._background_task_controller

    @property
    def workspace(self) -> Optional[Any]:
        return None

    @property
    def sys_operation(self) -> Optional[Any]:
        return None


def _prepend_context(content: Any, prefix: str) -> Any:
    from openjiuwen.harness_protocol import HarnessInput

    value = json_value_to_builtin(content.content)
    if isinstance(value, str):
        combined: Any = f"{prefix}\n\n{value}" if value else prefix
    elif isinstance(value, list) and all(isinstance(block, dict) for block in value):
        combined = [{"type": "text", "text": prefix}, *value]
    else:
        combined = f"{prefix}\n\n{json.dumps(value, ensure_ascii=False)}"
    return HarnessInput(content=combined, metadata=content.metadata)


def _member_round_kind(kind: TurnEventKind) -> str:
    return {
        TurnEventKind.STARTED: "started",
        TurnEventKind.PAUSED: "paused",
        TurnEventKind.RESUMED: "started",
        TurnEventKind.FINISHED: "finished",
        TurnEventKind.ABORTED: "aborted",
        TurnEventKind.FAILED: "failed",
    }[kind]


def _activity_name(value: Any) -> str | None:
    """Coerce a provider tool name to a string; ``None`` when absent."""
    if isinstance(value, str) and value:
        return value
    return None


def _activity_preview(value: Any) -> str | None:
    """Render a tool call/result payload as a compact one-line preview.

    Strings pass through untouched; structured payloads dump on one line so a
    spectator shows a preview, not a wall of JSON.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _failure_reason(*, message: str, code: Any = None, sdk_error_type: Any = None, http_status: Any = None) -> Any:
    from openjiuwen.agent_teams.schema.external_runtime_reliability import ExternalRuntimeFailureReason

    return ExternalRuntimeFailureReason(
        message=message or "",
        sdk_error_type=str(sdk_error_type or ""),
        sdk_error_code=str(code or ""),
        http_status=http_status if isinstance(http_status, int) else None,
    )


def _classify(error: TurnError | None) -> tuple[str, Any]:
    """Translate a protocol ``TurnError`` into the team reliability vocabulary."""
    from openjiuwen.agent_teams.schema.external_runtime_reliability import USER_ACTION_REQUIRED

    if error is None:
        return "sdk_error", _failure_reason(message="external harness turn failed without a structured error")
    category = error.category if error.category in USER_ACTION_REQUIRED else "sdk_error"
    provider_data = json_value_to_builtin(error.provider_data)
    data = provider_data if isinstance(provider_data, dict) else {}
    return category, _failure_reason(
        message=error.message,
        code=error.code,
        sdk_error_type=data.get("sdk_error_type"),
        http_status=data.get("http_status"),
    )


__all__ = [
    "ContextFactory",
    "ExternalHarnessMemberRuntime",
    "TeamContextAwareRuntime",
    "checkpoint_from_dict",
    "checkpoint_to_dict",
    "read_member_checkpoint",
]
