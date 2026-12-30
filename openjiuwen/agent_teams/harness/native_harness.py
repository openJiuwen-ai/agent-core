# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""NativeHarness: concurrent-safe interaction layer that IS a DeepAgent.

NativeHarness subclasses ``DeepAgent`` and drives the full task-loop kernel
(TaskLoopController / TaskScheduler / TaskLoopEventHandler / LoopCoordinator),
so it keeps every DeepAgent capability — task plan, stop conditions,
SESSION_SPAWN subagents, BEFORE/AFTER_TASK_ITERATION rails, follow-up rounds,
interrupt/resume, plan mode, DeepAgentState management. It only replaces the
*interaction model*: instead of DeepAgent's self-driving ``while`` loop
(``_run_task_loop``), a single supervisor coroutine drives one outer round at a
time via ``submit_round`` + ``wait_round_completion`` and decides whether to
continue using the same multi-round rules.

Why inherit instead of compose: the task-loop executor calls
``agent.react_agent.invoke(...)`` and fires BEFORE/AFTER_TASK_ITERATION on
``agent`` — both must resolve to *this* harness. A composed wrapper that calls
``react_agent.invoke`` directly would bypass the executor (and thus the whole
task loop). By being the DeepAgent, the harness reuses ``_setup_task_loop`` /
``load_state`` / ``save_state`` / ``_has_remaining_tasks`` verbatim.

Round execution model: the harness shares ONE task-loop kernel and ONE stream
lifecycle for its whole life. Each outer round runs in its own asyncio.Task
that submits a round to the controller and awaits completion; the real
``react_agent.invoke`` runs inside the controller's TaskScheduler under a known
``task_id``, so an immediate abort can cancel the *scheduler* task (truly
stopping the LLM/tool work) rather than orphaning it. A single forwarder
coroutine pumps ``session.stream_iterator()`` into the output queue; the stream
is closed only by ``stop()``.

Public API surface (all methods are concurrent-safe — each just enqueues a
control event and awaits an ack resolved solely by the supervisor coroutine):
- ``start(session=None)``: configure self from the provider, build the
  task-loop kernel, start the supervisor + forwarder.
- ``stop()``: cancel any active round, stop the controller, close outputs.
- ``outputs()``: queue-backed AsyncIterator of OutputSchema chunks.
- ``send(content, immediate=False)``: immediate=True steers the active round;
  immediate=False enqueues a follow-up consumed when the round finishes.
- ``abort(immediate=False)``: graceful (round finishes, no continuation) or
  immediate (cancel scheduler task + rollback to the last round boundary).
- ``pause()``: cancel the current round, roll back to its pre-round baseline,
  and cache its query so the next send concatenates and restarts it.
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error, raise_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.run_context import RunContext
from openjiuwen.core.context_engine.context.cancellation import (
    CancellationCause,
    clear_cancellation_cause,
    mark_cancellation_cause,
)
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
from openjiuwen.core.session.agent import Session
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.stream import OutputSchema
from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime
from openjiuwen.core.single_agent.interrupt.response import InterruptKind
from openjiuwen.extensions.observability.span_context import TrajectoryExecution, trajectory_producer
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPTION_KEY,
    match_answers,
    pending_interrupts,
)
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    InvokeInputs,
    RunKind,
    SteeringInput,
    init_rail,
)
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.goal.manager import GoalManager
from openjiuwen.harness.goal.schema import GoalStatus, GoalStopConfig
from openjiuwen.harness.goal.store import SessionGoalStore
from openjiuwen.harness.rails.task_completion_rail import TaskCompletionRail
from openjiuwen.harness.schema.interaction import InteractionEvent, InteractionEventType
from openjiuwen.harness.schema.state import DeepAgentState
from openjiuwen.agent_teams.fork import ForkContext
from openjiuwen.agent_teams.harness.control import (
    _CmdAbort,
    _CmdGoalWork,
    _CmdPause,
    _CmdResume,
    _CmdRoundFinished,
    _CmdSend,
    _CmdStop,
)
from openjiuwen.agent_teams.harness.async_tools import AsyncToolRuntime
from openjiuwen.agent_teams.harness.outputs import _END, _OutputIterator
from openjiuwen.agent_teams.harness.snapshot_rail import (
    COOPERATIVE_STOP_TYPE,
    PhaseSnapshotRail,
    capture_snapshot,
)
from openjiuwen.agent_teams.harness.state import (
    follow_up_context,
    ActiveRound,
    HarnessInternalState,
    HarnessState,
    InboxMessage,
    SafeStateSnapshot,
)
from openjiuwen.agent_teams.harness.turn import resolve_member_turn

if TYPE_CHECKING:
    from openjiuwen.agent_teams.schema.build_context import BuildContext
    from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
    from openjiuwen.core.single_agent.rail.base import AgentRail
    from openjiuwen.harness.schema.deep_agent_spec import TeamModelConfig

_COMPLETED_TURN_FORK_KEY = "team_completed_turn_fork"

# Events fired on the harness-private callback framework so a consumer (e.g. the
# team StreamController) can map harness lifecycle onto its own status machines
# without polling. Both fire inside the supervisor coroutine, so their ordering
# matches the phase/round transitions exactly — no observer sees a torn state.
#   harness.state -> kwargs: old (HarnessState), new (HarnessState), session_id
#   harness.round -> kwargs: kind (str), round_id (int), result (dict | None)
# ``kind`` is one of: started / finished / aborted / paused / failed.
# (Payload keys avoid ``event`` because that is ``trigger``'s own topic arg.)
_EVENT_STATE = "harness.state"
_EVENT_ROUND = "harness.round"
#   harness.goal  -> kwargs: goal (dict | None) — the goal record after a change,
#   None once it was cleared. Fired from whichever task changed the record.
_EVENT_GOAL = "harness.goal"
_EVENT_NAMESPACE = "native_harness"
_SLOW_ROUND_REPEAT_LOG_INTERVAL_SECONDS = 600.0


class _StartMode(Enum):
    """Describe the mutually exclusive ways an outer execution starts."""

    DEFAULT = "default"
    FOLLOW_UP = "follow_up"
    FAILURE_RETRY = "failure_retry"
    RESUME_CONTINUATION = "resume_continuation"
    CONTINUES_TURN = "continues_turn"


def _query_text(query: "str | list[str] | InteractiveInput") -> str | None:
    """Flatten a round query to replayable plain text.

    A batch of follow-ups joins the way the inner agent joins it; an
    ``InteractiveInput`` is a single-round resume payload and has no replayable
    text at all, so it yields None.
    """
    if isinstance(query, str):
        return query
    if isinstance(query, list):
        return "\n".join(query)
    return None


def _in_flight_round_already_carries_answer(query: Any, incoming: Any) -> bool:
    """Return whether the running round already admitted this interrupt answer."""
    if not isinstance(query, InteractiveInput) or not isinstance(incoming, InteractiveInput):
        return False
    for field in ("interrupt_answers", "user_inputs"):
        running = getattr(query, field, None) or {}
        asked = getattr(incoming, field, None) or {}
        if isinstance(running, dict) and isinstance(asked, dict) and set(asked) & set(running):
            return True
    return False


class NativeHarness(DeepAgent):
    """Concurrent-safe multi-round interaction wrapper that is itself a DeepAgent.

    The harness configures itself directly from a ``DeepAgentSpec`` (forward
    construction): the constructor resolves its construction parts and applies
    them onto this instance, which then runs as the real DeepAgent. The harness
    owns one ``Session`` (auto-created or injected) reused across all rounds.

    All external API methods push a control event onto an internal channel; the
    supervisor coroutine consumes events serially, mutating
    ``HarnessInternalState`` as the sole writer. Concurrency safety is by
    construction: external callers never observe a half-transitioned state.

    Structurally implements ``HarnessProtocol`` (verified via ``isinstance``).
    """

    def __init__(
        self,
        agent_spec: "DeepAgentSpec",
        build_context: "BuildContext | None" = None,
        extra_rails: "list[AgentRail] | None" = None,
        *,
        resolved_parts: Any = None,
    ) -> None:
        """Initialize a NativeHarness that configures itself from a spec.

        Forward construction mirrors ``DeepAgentSpec.build``: resolve the spec's
        parts up-front, construct the underlying DeepAgent with the spec's real
        card (no placeholder, no throwaway template), then apply config + tools +
        rails onto this instance. Synchronous, so a host can read ``workspace`` /
        ``sys_operation`` off ``deep_config`` right after construction.

        Args:
            agent_spec: The DeepAgentSpec this harness materializes itself from.
            build_context: Optional runtime carrier forwarded to capability
                providers during ``resolve_parts``.
            extra_rails: Additional rails not declared in ``agent_spec.rails``
                (transitional team-side rails; folded into the spec later).
                Mounted after the spec rails.
        """
        from openjiuwen.harness.factory import apply_deep_agent_parts

        # Resolve parts before super().__init__ so the spec's real card
        # configures this DeepAgent at construction (mirrors
        # ``DeepAgentSpec.build``'s ``DeepAgent(parts.config.card)``).
        parts = resolved_parts if resolved_parts is not None else agent_spec.resolve_parts(build_context)
        super().__init__(parts.config.card)

        self._agent_spec = agent_spec
        self._build_context = build_context
        self._extra_rails: list[AgentRail] = list(extra_rails) if extra_rails else []
        self._session: Session | None = None
        self.track_completed_turn_fork = False
        self._owns_session: bool = False
        self._slow_round_log_after_seconds: float | None = parts.config.completion_timeout
        self._st = HarnessInternalState()
        self.merge_follow_ups = False
        self._control: asyncio.Queue = asyncio.Queue()
        # Harness-private event bus; consumers subscribe via
        # ``subscribe(on_state=, on_round=)``. Metrics/logging off — these fire
        # on the supervisor hot path.
        self._events = AsyncCallbackFramework(enable_metrics=False, enable_logging=False)
        # Tracks inner-loop phase, snapshots iteration boundaries, and drives the
        # cooperative stop for pause / graceful abort. Holds a back-ref to this
        # harness: a ContextVar would read None inside the TaskScheduler exec
        # task where the inner loop actually runs.
        self._snapshot_rail = PhaseSnapshotRail(self)
        self._forwarder_task: asyncio.Task | None = None
        self._native_stop_task: asyncio.Task[None] | None = None
        self._started_event = asyncio.Event()
        self._starting: bool = False
        # ``_prepared``: ensure_initialized (async rail init) done. The sync
        # config below already ran, so ``start`` only spins up supervisor +
        # session.
        self._prepared: bool = False
        # Async background-tool runtime (lazy): tracks two-phase async tools and
        # injects their completion via this harness's ``send``. None until first
        # async tool launches; ``stop`` cancels any in-flight tasks.
        self._async_tool_runtime: "AsyncToolRuntime | None" = None
        # External pause/resume control surface, attached by TeamHarness when a
        # BackgroundTaskController is threaded through run_agent_team_streaming.
        # None unless an embedder supplied one; SwarmflowTool reads it to register
        # its run handle for pause/resume.
        self.background_task_controller: Any = None
        # Goal support, off until ``enable_goal`` is called before ``start``.
        # ``_goal_ready`` lets the host hold a goal attempt back until its own
        # precondition holds; None means an attempt may start whenever the
        # harness would otherwise go idle.
        self._goal_stop_config: GoalStopConfig | None = None
        self._goal_ready: Callable[[], Awaitable[bool]] | None = None
        self._goal_event_tasks: set[asyncio.Task] = set()

        # Apply config + tools + spec rails directly onto this instance — no
        # throwaway template DeepAgent.
        apply_deep_agent_parts(self, parts)
        if build_context is not None:
            self.ability_manager.execution_environment_resolver = build_context.resolve_execution_environment
        # Transitional team-side rails not yet declared in ``agent_spec.rails``.
        # Mounted after the spec rails so init order matches the legacy path.
        for rail in self._extra_rails:
            self.add_rail(rail)
        # Phase-tracking + boundary-snapshot rail. add_rail routes per event: the
        # model/tool/react-iteration hooks bridge onto the inner ReActAgent,
        # AFTER_TASK_ITERATION stays on this outer DeepAgent.
        self.add_rail(self._snapshot_rail)

    def _wire_inner_react_agent(self, react_agent: Any) -> None:
        """Apply harness-local usage attribution to an inner agent."""
        react_agent.set_runtime_context(
            usage_build_context=self._build_context,
            usage_agent_id=self.card.id,
        )

    def _create_react_agent(self) -> Any:
        """Create an inner agent with harness-owned usage attribution."""
        react_agent = super()._create_react_agent()
        self._wire_inner_react_agent(react_agent)
        return react_agent

    def set_react_agent(self, react_agent: Any, initialized: bool = False) -> "NativeHarness":
        """Replace the inner agent without dropping harness-owned wiring."""
        super().set_react_agent(react_agent, initialized)
        self._wire_inner_react_agent(react_agent)
        return self

    # ------------------------------------------------------------------
    # Read-only accessors
    # ------------------------------------------------------------------

    @property
    def model(self) -> str | None:
        """The harness's model name (from ``deep_config → react_agent config``)."""
        if self._react_agent is not None:
            return self._react_agent.config.model_name
        return None

    def replace_model(
        self, model: "TeamModelConfig", *, kv_cache_affinity_config: Any = None, client: Any = None
    ) -> None:
        """Run this harness on ``model`` from its next round on.

        The session and every rail stay as they are. ``configure`` is not
        used for this: it queues the config-driven rails again, and the next
        initialisation would register a second copy of each.

        Must be called while no round is running. ``client`` is a model
        client already built from ``model``; one is built here when none is
        given.
        """
        # The runtime config carries a built client, not the serialisable spec.
        if client is None:
            client = model.build()
        updates: dict[str, Any] = {"model": client}
        if kv_cache_affinity_config is not None:
            updates["kv_cache_affinity_config"] = kv_cache_affinity_config
        config = replace(self._deep_config, **updates)
        # The running agent takes the new config first, so that a reload
        # that fails leaves the harness as it was.
        self._hot_reload_model(config)
        self._deep_config = config
        # The reload keeps the client when only the model name changed, so
        # two models on one endpoint would go on sharing the first client.
        # A harness that is not initialised yet has no agent to give the
        # client to; its first initialisation builds one from the config.
        if self._react_agent is not None:
            self._react_agent.set_llm(client)

    @property
    def build_context(self) -> "BuildContext | None":
        """Runtime carrier forwarded to capability providers at build time."""
        return self._build_context

    @property
    def state(self) -> HarnessState:
        """Current lifecycle phase."""
        return self._st.phase

    @property
    def session(self) -> Session | None:
        """The session this harness runs on, or None before ``start()``."""
        return self._session

    @property
    def session_id(self) -> str | None:
        """Owned (or injected) session id, or None before ``start()``."""
        return self._session.get_session_id() if self._session is not None else None

    def capture_completed_turn_fork(self) -> ForkContext:
        """Return the last completed turn's context while this member is idle."""
        session = self._session
        if session is None:
            raise ValueError("member has no active native session")
        has_pending_work = bool(self._st.pending_queue) or not self._control.empty()
        has_interrupt = session.get_state(INTERRUPTION_KEY) is not None
        if self.state is not HarnessState.IDLE or has_pending_work or has_interrupt:
            raise ValueError("member must be idle with no pending interrupt; retry after it settles")
        messages = session.get_state(_COMPLETED_TURN_FORK_KEY)
        if not messages:
            raise ValueError("member has no completed turn available to fork")
        return ForkContext(messages=messages)

    @property
    def paused_query(self) -> str | None:
        """Originating query of the paused round, when PAUSED.

        The coordination layer persists this so a later cold start can continue
        the round: ``pause -> stop -> start`` becomes ``pause -> resume``.
        """
        return self._st.paused_query

    @property
    def paused_needs_query_replay(self) -> bool:
        """Whether resuming the paused round must re-append ``paused_query``.

        True when ``pause()`` interrupted iteration 0's model call before any
        iteration boundary existed and rolled back to ``pre_round_snapshot``,
        which unwound the round's originating user turn out of context.
        """
        return self._st.paused_needs_query_replay

    @property
    def active_round(self) -> ActiveRound | None:
        """Round currently in flight, or None when no round is running.

        Rails read the live round through this accessor: the inner loop runs
        inside the TaskScheduler exec task, so a ContextVar lookup comes back
        empty there and only a harness back-reference is valid from any task.
        """
        return self._st.active

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def _prepare(self) -> None:
        """Initialize base rails, then apply the serialized AgentTemplate.

        Idempotent. ``start`` calls this first; the synchronous config + rail
        mounting already ran in ``__init__``.  The base rails are initialized
        before the template is hot-loaded because template skills bind onto an
        existing ``SkillUseRail``.  No model invocation can happen until this
        method returns, so the member still starts with the complete template.
        """
        if self._prepared:
            return
        await self.ensure_initialized()
        raw_template = getattr(self._agent_spec, "agent_template_spec", None)
        if raw_template is not None:
            from openjiuwen.harness.schema.extension_spec import AgentTemplateSpec

            template = AgentTemplateSpec.model_validate(raw_template)
            await self.load_agent_template_spec(template, context=self._build_context)
        self._prepared = True

    async def run_once(self, content: "str | InteractiveInput", *, session: Session | None = None) -> dict[str, Any]:
        """Run one non-streaming execution and return the ``Runner.run_agent`` dict.

        Bypasses the supervisor entirely: there is no steering, no external
        multi-round interaction, and no ``outputs()`` stream. The execution is a
        plain ``DeepAgent.invoke`` — the spec's ``enable_task_loop`` decides
        whether it runs a single ReAct round or self-drives the full task loop
        (so DeepAgent's todo planning is preserved). Used by single-shot callers
        (e.g. swarmflow workers) that want a teammate-equivalent agent without the
        streaming interaction model.

        Args:
            content: The query for this execution (an ``InteractiveInput`` resumes
                a pending interrupt, mirroring ``invoke``).
            session: Optional externally-managed session. When omitted the harness
                creates and tears down its own session.

        Returns:
            The invoke result dict, e.g. ``{"output": ..., "result_type": ...}``.
        """
        if self._st.supervisor_task is not None:
            raise_error(
                StatusCode.DEEPAGENT_RUNTIME_ERROR,
                error_msg="run_once cannot run while the supervisor is active (use send()).",
            )
        await self._prepare()
        owns_session = session is None
        if owns_session:
            sess = Session(card=self.card)
            await sess.pre_run()
        else:
            sess = session
        self._session = sess
        self._owns_session = owns_session
        try:
            return await self.invoke({"query": content}, sess)
        finally:
            if owns_session:
                try:
                    await sess.post_run()
                except Exception:
                    logger.exception("[NativeHarness] run_once session post_run failed")
            try:
                self.ability_manager.teardown_tools()
            except Exception:
                logger.exception("[NativeHarness] run_once tool teardown failed")

    async def start(self, *, session: Session | None = None) -> None:
        """Configure self from the provider, build the task-loop kernel, start supervisor.

        Idempotent and safe against concurrent calls: a ``_starting`` guard
        plus the post-init ``supervisor_task`` check ensure only one caller
        performs initialization.

        Args:
            session: Optional externally-managed session to reuse across
                rounds. When omitted, the harness creates its own session and
                runs ``post_run`` on it at ``stop()``.
        """
        if self._st.supervisor_task is not None or self._starting:
            return
        self._starting = True
        try:
            await self._prepare()

            if session is None:
                self._session = Session(card=self.card)
                self._owns_session = True
                await self._session.pre_run()
            else:
                self._session = session
                self._owns_session = False

            # Build the task-loop kernel once and reuse it across rounds.
            coordinator, controller = await self._setup_task_loop(self._session)
            await controller.bind_session(self._session)
            coordinator.reset()
            self._bound_session_id = self._session.get_session_id()
            if self._goal_stop_config is not None:
                await self._setup_goal(self._session, self._goal_stop_config)

            self._st.supervisor_task = asyncio.create_task(
                self._supervisor(self._session),
                name=f"native_harness_supervisor[{self.session_id}]",
            )
            self._forwarder_task = asyncio.create_task(
                self._forward_outputs(),
                name=f"native_harness_forwarder[{self.session_id}]",
            )
            await self._started_event.wait()
            logger.info("[NativeHarness] started session=%s", self.session_id)
        finally:
            self._starting = False

    async def stop(self) -> None:
        """Cancel any active round, stop the controller, close outputs.

        Safe to call multiple times. Blocks until the supervisor and forwarder
        have finished and the owned session (if any) is torn down.
        """
        supervisor = self._st.supervisor_task
        if supervisor is None:
            return
        if self._native_stop_task is None:
            if self._st.phase is HarnessState.TERMINATED and self._interaction_trajectory_execution is None:
                return
            self._native_stop_task = asyncio.create_task(self._stop_runtime(supervisor))
            self._native_stop_task.add_done_callback(self._clear_failed_stop_task)
        # A cancelled caller does not interrupt teardown or cancel the supervisor.
        await asyncio.shield(self._native_stop_task)

    def _clear_failed_stop_task(self, task: asyncio.Task[None]) -> None:
        if (task.cancelled() or task.exception() is not None) and self._native_stop_task is task:
            self._native_stop_task = None

    async def _stop_runtime(self, supervisor: asyncio.Task) -> None:
        stop_requested = False
        try:
            # Cancel background tools before they can inject into the stopping harness.
            if self._async_tool_runtime is not None:
                self._async_tool_runtime.cancel_all()
            if self._st.phase is not HarnessState.TERMINATED and not supervisor.done():
                ack: asyncio.Future = asyncio.get_running_loop().create_future()
                await self._control.put(_CmdStop(ack=ack))
                stop_requested = True
                await asyncio.wait((ack, supervisor), return_when=asyncio.FIRST_COMPLETED)
                if ack.done() and not ack.cancelled():
                    error = ack.exception()
                    if error is not None:
                        logger.debug("[NativeHarness] stop ack rejected", exc_info=error)
            try:
                await asyncio.shield(supervisor)
            except asyncio.CancelledError:
                if not supervisor.cancelled():
                    raise
            await self._teardown_stopped_runtime()
        finally:
            if supervisor.done():
                self._finish_stopped_trajectory()
            elif stop_requested:
                supervisor.add_done_callback(self._finish_stopped_trajectory)

    def _finish_stopped_trajectory(self, _supervisor: asyncio.Task | None = None) -> None:
        # A command ahead of Stop may have admitted another round before the supervisor exited.
        self._finish_interaction_trajectory_execution(self._interaction_trajectory_execution)

    async def _teardown_stopped_runtime(self) -> None:
        # Tear down the shared task-loop kernel.
        controller = self.loop_controller
        if controller is not None and self._session is not None:
            try:
                await controller.unbind_session(self._session)
            except Exception:
                logger.exception("[NativeHarness] unbind_session failed during stop")
            try:
                await controller.stop()
            except Exception:
                logger.exception("[NativeHarness] controller.stop failed during stop")

        # Closing the stream sends END_FRAME, which lets the forwarder's
        # stream_iterator terminate and push the _END sentinel.
        if self._session is not None:
            try:
                await self._session.close_stream()
            except Exception:
                logger.exception("[NativeHarness] close_stream failed during stop")
        if self._forwarder_task is not None:
            try:
                await self._forwarder_task
            except asyncio.CancelledError:
                pass

        if self._owns_session and self._session is not None:
            try:
                await self._session.post_run()
            except Exception:
                logger.exception("[NativeHarness] session.post_run failed")
        # Drop all subscriber callbacks so a stopped harness holds no references
        # to consumer closures (the supervisor no longer fires events).
        await self._events.unregister_namespace(_EVENT_NAMESPACE)
        # Round-end teardown: remove this agent's per-agent (stateful) tools from
        # the process-global resource manager. The native is rebuilt every run
        # cycle (TeamHarness.start), so without this each cycle re-registers every
        # tool over a stale id and add_ability's refresh path logs a warning per
        # tool. Stateless shared tools are left in place for other agents.
        try:
            self.ability_manager.teardown_tools()
        except Exception:
            logger.exception("[NativeHarness] tool teardown failed during stop")
        # Round-end also drops instance-namespaced callbacks: the native is
        # rebuilt next cycle with a new instance id, and without this the old
        # registrations stay pinned in Runner.callback_framework (issue#5240).
        # Rails dual-write ``_BRIDGE_EVENTS`` onto the inner ``_react_agent``
        # namespace, so that manager must be cleared too — otherwise each
        # TeamHarness rebuild leaves a react-agent namespace behind and RSS
        # still grows linearly across rounds.
        try:
            await self._agent_callback_manager.clear()
        except Exception:
            logger.exception("[NativeHarness] callback clear failed during stop")
        react_agent = self._react_agent
        if react_agent is not None and react_agent is not self:
            react_callbacks = getattr(react_agent, "agent_callback_manager", None) or getattr(
                react_agent, "_agent_callback_manager", None
            )
            if react_callbacks is not None:
                try:
                    await react_callbacks.clear()
                except Exception:
                    logger.exception(
                        "[NativeHarness] react agent callback clear failed during stop"
                    )
        logger.info("[NativeHarness] stopped session=%s", self.session_id)

    async def dispose(self) -> None:
        """Permanently destroy this native: aclose it, then release its resources.

        Distinct from :meth:`stop`, which is round-end teardown — the native is
        rebuilt next cycle on the same session, so its ``sys_operation`` (id
        stable per session) is deliberately kept alive for reuse. ``dispose`` is
        the destruction hook the permanent-teardown path (coordination stop /
        session discard / member shutdown) calls instead: it drops this agent's
        ``sys_operation`` from the process-global resource manager so a shut-down
        member or discarded session does not leak it. Nothing else removes it
        individually — only ``Runner.stop`` would otherwise clear it at process
        exit.

        ``aclose`` (which calls ``stop``) is used instead of ``stop`` alone so
        callbacks, tools, react agent, and subagent controls are released in one
        place. The supervisor is stopped first because the permanent-teardown
        path does not always run round-end ``finalize_round`` beforehand (e.g. an
        external ``stop_team`` or a session switch): the native may still be
        alive with its ``ContextEngine`` reading/writing through
        ``sys_operation``, so removing it under a live supervisor would yank a
        resource still in use. ``aclose``/``stop`` are idempotent, so this is a
        no-op when ``finalize_round`` already stopped the native. Idempotent
        overall and safe to call more than once.
        """
        await self.aclose()

        from openjiuwen.core.runner import Runner

        config = self.deep_config
        await self.close_team_memory()
        await self._close_memory_managers(config)
        sys_op = config.sys_operation if config is not None else None
        if sys_op is None:
            return
        # Quiet idempotence: only remove when still present, so a second dispose
        # (or a dispose after Runner.stop already cleared everything) is a no-op.
        if Runner.resource_mgr.get_sys_operation(sys_op.id) is not None:
            Runner.resource_mgr.remove_sys_operation(sys_op.id)

    async def close_team_memory(self) -> None:
        """Retire this responder's Rails; background cleanup returns their leases.

        Also used before replacing a terminated native; unlike dispose, this
        preserves sys_operation and other resources reused by the next cycle.
        Pending memory writes never delay this caller or the next native.
        """
        from openjiuwen.harness.rails.memory.jiuwen_team_memory_rail import JiuwenTeamMemoryRail

        for rail in self.find_rails_by_type((JiuwenTeamMemoryRail,)):
            try:
                rail.close_in_background()
            except Exception:
                logger.exception("[NativeHarness] closing team memory failed")

    async def _close_memory_managers(self, config: Any) -> None:
        """Release the memory index managers this member's rails opened.

        They live in the process-global ``INDEX_CACHE`` keyed by card id and
        workspace, each with its own watchdog threads and SQLite connection.
        """
        workspace = getattr(config, "workspace", None) if config is not None else None
        if workspace is None or self.card is None:
            return
        from openjiuwen.core.memory.lite.manager import aclose_memory_managers_for

        try:
            closed = await aclose_memory_managers_for(self.card.id, workspace)
        except Exception:
            logger.exception("[NativeHarness] closing memory managers failed")
            return
        if closed:
            logger.info("[NativeHarness] closed %d memory manager(s) for %s", closed, self.card.id)

    def outputs(self) -> AsyncIterator[Any]:
        """Return an AsyncIterator over output chunks.

        Single-consumer contract: the terminating ``_END`` sentinel is emitted
        exactly once, so only one iterator can drain to completion. Wrap
        externally if broadcast or reconnect semantics are needed. The iterator
        ends cleanly after ``stop()`` closes the stream.
        """
        return _OutputIterator(self._st.output_queue)

    # ------------------------------------------------------------------
    # Event subscription
    # ------------------------------------------------------------------

    async def subscribe(
        self,
        *,
        on_state: Callable[..., Any] | None = None,
        on_round: Callable[..., Any] | None = None,
        on_goal: Callable[..., Any] | None = None,
    ) -> None:
        """Register optional lifecycle callbacks on the harness event bus.

        ``on_state`` fires on every phase transition (kwargs ``old`` / ``new``
        (``HarnessState``) / ``session_id``); ``on_round`` fires on every round
        transition (kwargs ``kind`` (str) / ``round_id`` (int) / ``result``
        (dict | None)). Both are keyword-only and optional; only the non-None
        callbacks are registered. The framework narrows kwargs to each
        callback's declared parameters, so a consumer may accept only the subset
        it needs. Callbacks run inside the supervisor coroutine and must be cheap
        and non-blocking.

        Args:
            on_state: Async callable receiving the ``harness.state`` payload.
            on_round: Async callable receiving the ``harness.round`` payload.
            on_goal: Async callable receiving the ``harness.goal`` payload
                (kwarg ``goal``: the record as a dict, or None once cleared).
                Unlike the other two it does not run in the supervisor.
        """
        if on_state is not None:
            await self._events.register(_EVENT_STATE, on_state, namespace=_EVENT_NAMESPACE)
        if on_round is not None:
            await self._events.register(_EVENT_ROUND, on_round, namespace=_EVENT_NAMESPACE)
        if on_goal is not None:
            await self._events.register(_EVENT_GOAL, on_goal, namespace=_EVENT_NAMESPACE)

    # ------------------------------------------------------------------
    # External API: send / abort / pause
    # ------------------------------------------------------------------

    async def send(
        self,
        content: "str | InteractiveInput",
        *,
        immediate: bool = False,
        run_context: RunContext | None = None,
    ) -> str:
        """Push an inbound message to the supervisor.

        ``content`` may be an ``InteractiveInput`` carrying an interrupt resume.
        It still starts a round via ``submit_round``; the task-loop executor
        extracts the InteractiveInput and the inner ReAct agent resumes the
        interrupted turn instead of starting fresh. A resume round settles to
        IDLE on completion rather than continuing the task plan.

        Behavior by phase:
        - IDLE: queues ordinary input while a permission interrupt is pending;
          otherwise starts a round with ``content``. Use ``InteractiveInput``
          to answer the pending permission.
        - RUNNING + immediate=True: steers the active round (injected at the
          next ReAct iteration top).
        - RUNNING + immediate=False: enqueued as a follow-up; consumed when the
          active round finishes.
        - PAUSED: ``immediate`` is ignored. ``content`` is concatenated onto the
          cached query and the merged query starts a new round.
        - TERMINATED: raises.

        Args:
            content: Raw user content.
            immediate: See above; ignored when PAUSED.

        Returns:
            The monotonic sequence id of this message.
        """
        return await self._send(content, immediate=immediate, run_context=run_context)

    async def resume_interrupt(
        self, content: InteractiveInput, *, run_context: RunContext | None = None,
    ) -> str:
        """Match and admit a Team answer in the supervisor's control command."""
        return await self._send(content, run_context=run_context, require_pending_interrupt=True)

    async def _send(
        self,
        content: Any,
        *,
        immediate: bool = False,
        run_context: RunContext | None = None,
        require_pending_interrupt: bool = False,
    ) -> str:
        self._require_alive()
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        msg = InboxMessage(
            seq=0,
            content=content,
            immediate=immediate,
            run_context=run_context,
        )
        await self._control.put(_CmdSend(msg=msg, ack=ack, require_pending_interrupt=require_pending_interrupt))
        return await ack

    def leader_stop(self) -> dict | None:
        """Return the persisted explicit-stop barrier, outside rollback state."""
        if not (self.merge_follow_ups):
            return None
        value = self._session.get_state("team_leader_stop") if self._session is not None else None
        return value if isinstance(value, dict) and value else None

    def set_leader_stop(self, marker: dict | None) -> None:
        """Only the team mailbox may release this barrier for a new leader input."""
        if self._session is not None:
            self._session.update_state({"team_leader_stop": marker})

    async def abort(self, *, immediate: bool = False) -> None:
        """Abort the current round; the harness settles to IDLE.

        - immediate=False (graceful): if the LLM has not started, the loop exits
          at once; otherwise the in-flight iteration (LLM + tools) runs to
          completion and the loop exits at the next model-call boundary. No
          rollback.
        - immediate=True: cancel the scheduler task running the round (truly
          stopping the LLM/tool work) and roll context+state back to the nearest
          inner iteration boundary (or the pre-round baseline if none completed),
          then reset the coordinator. Tool side effects already performed are NOT
          undone.

        After an abort the round is gone: a later ``send()`` starts a fresh one.
        Contrast ``pause()`` / ``resume()``, which continue the round in place.

        Args:
            immediate: Interrupt the in-flight iteration (True) or let it finish
                (False).
        """
        self._require_alive()
        if self._st.active is not None:
            mark_cancellation_cause(self.session_id, CancellationCause.CANCEL)
        elif self._st.phase is HarnessState.PAUSED:
            # Aborting a paused harness discards the parked round without
            # any cancellation; the PAUSE mark's purpose ends here — drop
            # it so the next round inside the TTL window is not mislabeled
            # as user_pause.
            clear_cancellation_cause(self.session_id)
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._control.put(_CmdAbort(immediate=immediate, ack=ack))
        await ack

    async def pause(self) -> None:
        """Pause at the nearest inner ReAct iteration boundary; stay resumable.

        If the inner loop is parked in a model call (no tool_calls committed
        yet), that call is interrupted and context rewinds to the previous
        iteration boundary. If an iteration's tools are running, they run to
        completion first — tool side effects are irreversible — and the loop
        stops at the following boundary.

        Either way the harness settles to PAUSED with its context preserved at a
        clean boundary; ``resume()`` continues in place from there. Awaiting this
        coroutine returns only once PAUSED has been reached.
        """
        self._require_alive()
        # Guard on an active round, mirroring abort(): _on_pause is a no-op
        # from IDLE / PAUSED / without an active round, and a stray mark
        # would relabel a later internal failure as user pause within the
        # registry TTL.
        if self._st.active is not None:
            mark_cancellation_cause(self.session_id, CancellationCause.PAUSE)
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._control.put(_CmdPause(ack=ack))
        await ack

    async def resume(
        self,
        *,
        query: str | None = None,
        replay_query: bool = False,
    ) -> None:
        """Resume a paused round in place, continuing from its boundary.

        Starts a continuation round over the preserved context: no new user turn
        is appended, so the agent picks up exactly where ``pause()`` stopped it.

        - **warm** (harness is PAUSED): the round is still in memory and its
          cached query is reused; ``query`` is ignored.
        - **cold** (harness is IDLE and ``query`` is given): this harness was
          rebuilt after a stop and its context was restored from the session
          checkpoint. Continue over that context, using the query the pause
          recorded. When ``replay_query`` is True (iteration 0 was paused and
          rolled back to ``pre_round_snapshot``), re-append ``query`` as a user
          turn so the originating prompt is not lost.

        No-op in any other state.
        """
        self._require_alive()
        clear_cancellation_cause(self.session_id)
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._control.put(
            _CmdResume(ack=ack, query=query, replay_query=replay_query)
        )
        await ack

    # ------------------------------------------------------------------
    # Auto-invoke override (session_spawn): route through the supervisor.
    # ------------------------------------------------------------------

    async def schedule_auto_invoke_on_spawn_done(
        self,
        query: str,
        delay: float = 0.5,
    ) -> None:
        """Route a SESSION_SPAWN-completion auto-invoke through the supervisor.

        DeepAgent's default schedules ``self.invoke(...)`` directly, which would
        bypass the single-writer supervisor and race the round driver. Instead,
        after a short merge delay, enqueue the spawn summary as a non-immediate
        send so the supervisor either starts a round (when IDLE) or queues it as
        a follow-up (when RUNNING) — preserving the single-round-source model.

        Args:
            query: The spawn-completion summary to feed back to the agent.
            delay: Delay in seconds to merge multiple concurrent spawn
                completions (mirrors the base contract).
        """
        await asyncio.sleep(delay)
        self._auto_invoke_scheduled = False

        if self._st.phase is HarnessState.TERMINATED:
            return
        if self._st.supervisor_task is None:
            logger.warning("[NativeHarness] auto-invoke before start; skipping")
            return

        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        msg = InboxMessage(seq=0, content=query, immediate=False)
        await self._control.put(_CmdSend(msg=msg, ack=ack))
        try:
            await ack
        except Exception:
            logger.debug("[NativeHarness] auto-invoke send rejected", exc_info=True)

    # ------------------------------------------------------------------
    # Async background tools
    # ------------------------------------------------------------------

    @property
    def async_tool_runtime(self) -> AsyncToolRuntime:
        """The per-harness async-tool runtime (lazily created).

        Completion is injected through ``send(text, immediate=False)`` so the
        result reaches the model on the next round (IDLE) or as a follow-up
        (RUNNING) — never as a suspended ``tool_result``.
        """
        if self._async_tool_runtime is None:
            self._async_tool_runtime = AsyncToolRuntime(
                inject=self._inject_async_completion,
                on_trajectory_task_done=self._release_idle_trajectory,
            )
        return self._async_tool_runtime

    async def _inject_async_completion(self, text: str) -> None:
        """Feed an async tool's completion text back as a non-immediate send."""
        await self.send(text, immediate=False)

    def launch_async_tool(
        self,
        task_id: str,
        coro_factory: "Callable[[], Any]",
        *,
        tool_name: str,
        description: str,
        format_completed: "Callable[[Any], str | None] | None" = None,
        format_failed: "Callable[[str], str | None] | None" = None,
    ) -> None:
        """Launch a background async-tool task tracked by this harness.

        Args:
            task_id: Caller-generated unique id for this run.
            coro_factory: Zero-arg factory returning the coroutine to run.
            tool_name: The launching tool's name (for the completion message).
            description: Human-readable task description (for the registry).
            format_completed: Optional callback to render completion injection text.
            format_failed: Optional callback to render failure injection text.
        """
        self.async_tool_runtime.launch(
            task_id,
            coro_factory,
            tool_name=tool_name,
            description=description,
            format_completed=format_completed,
            format_failed=format_failed,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _require_alive(self) -> None:
        """Raise if the harness is stopped or not started."""
        if self._st.phase is HarnessState.TERMINATED:
            raise_error(
                StatusCode.DEEPAGENT_RUNTIME_ERROR,
                error_msg="NativeHarness already stopped.",
            )
        if self._st.supervisor_task is None:
            raise_error(
                StatusCode.DEEPAGENT_RUNTIME_ERROR,
                error_msg="NativeHarness not started. Call start() first.",
            )

    # ------------------------------------------------------------------
    # Supervisor main loop
    # ------------------------------------------------------------------

    async def _supervisor(self, session: Session) -> None:
        """Main supervisor coroutine; sole writer of HarnessInternalState."""
        # This loop drives the inner ReActAgent directly, bypassing the
        # AgentRuntime registration in DeepAgent.invoke().
        self._bind_session_runtime(session)
        self._started_event.set()
        crashed_cmd: Any = None
        crash_exc: BaseException | None = None
        try:
            while self._st.phase is not HarnessState.TERMINATED:
                cmd = await self._control.get()
                if isinstance(cmd, _CmdStop):
                    await self._on_stop(cmd)
                    break
                try:
                    await self._dispatch(cmd)
                except Exception as exc:  # noqa: BLE001 - handler crash is terminal
                    crashed_cmd = cmd
                    crash_exc = exc
                    raise
        except Exception:
            logger.exception("[NativeHarness] supervisor crashed; terminating")
            self._st.phase = HarnessState.TERMINATED
        finally:
            get_agent_runtime().unbind(session.get_session_id(), self)
            # Resolve every ack that will otherwise never be answered, so no
            # external caller hangs forever. Covers the crashed command and
            # anything queued behind it (including commands queued after Stop).
            self._fail_remaining_commands(crashed_cmd, crash_exc)
            if crash_exc is not None:
                # close_stream won't run on the crash path; unblock outputs().
                await self._st.output_queue.put(_END)

    async def _dispatch(self, cmd: Any) -> None:
        """Route a non-Stop control event to its handler."""
        if isinstance(cmd, _CmdSend):
            await self._on_send(cmd)
        elif isinstance(cmd, _CmdAbort):
            await self._on_abort(cmd)
        elif isinstance(cmd, _CmdPause):
            await self._on_pause(cmd)
        elif isinstance(cmd, _CmdResume):
            await self._on_resume(cmd)
        elif isinstance(cmd, _CmdRoundFinished):
            await self._on_round_done(cmd)
        elif isinstance(cmd, _CmdGoalWork):
            await self._on_goal_work()
        else:  # pragma: no cover - defensive
            logger.warning("[NativeHarness] unknown control event: %r", cmd)

    def _fail_remaining_commands(
        self,
        crashed_cmd: Any,
        crash_exc: BaseException | None,
    ) -> None:
        """Reject the acks of the crashed command and all queued commands.

        Without this, a supervisor that crashed (or stopped with commands still
        queued behind ``_CmdStop``) would leave callers blocked on
        ``await ack`` forever.
        """
        err = crash_exc if crash_exc is not None else build_error(
            StatusCode.DEEPAGENT_RUNTIME_ERROR,
            error_msg="NativeHarness stopped before this command was handled.",
        )
        pending = []
        if crashed_cmd is not None:
            pending.append(crashed_cmd)
        while True:
            try:
                pending.append(self._control.get_nowait())
            except asyncio.QueueEmpty:
                break
        for cmd in pending:
            ack = getattr(cmd, "ack", None)
            if ack is not None and not ack.done():
                ack.set_exception(err)

    # ------------------------------------------------------------------
    # Event handlers (single-writer, serialized by supervisor)
    # ------------------------------------------------------------------

    @staticmethod
    def _ack(fut: "asyncio.Future | None", value: Any) -> None:
        """Resolve a command's ack future unless the caller already abandoned it.

        During teardown the awaiting coroutine (e.g. an async-tool completion
        injection cancelled by :meth:`stop`) may have cancelled its ack future
        before the supervisor dequeues the command. Setting a result on an
        already-done future raises ``InvalidStateError`` and crashes the
        supervisor, so skip it — nobody is waiting. Mirrors the ``not ack.done()``
        guard already used on the error path.
        """
        if fut is not None and not fut.done():
            fut.set_result(value)

    async def _on_send(self, cmd: _CmdSend) -> None:
        """Route a send according to current phase."""
        if self.leader_stop() is not None:
            self._ack(cmd.ack, None)
            return
        if cmd.require_pending_interrupt:
            if cmd.ack.done():
                return
            reason = None
            if self._st.phase in (HarnessState.RUNNING, HarnessState.PAUSING):
                active = self._st.active
                query = active.original_query if active is not None else None
                if _in_flight_round_already_carries_answer(query, cmd.msg.content):
                    # This click is the card the running round already admitted.
                    reason = "interrupt_already_resolved"
                else:
                    reason = "interrupt_resume_busy"
            elif self._session is None:
                reason = "interrupt_resume_unavailable"
            elif not isinstance(cmd.msg.content, InteractiveInput):
                reason = "unsupported_interactive_input"
            else:
                try:
                    pending = pending_interrupts(self._session.get_state(INTERRUPTION_KEY))
                except Exception:
                    logger.warning("interrupt resume could not read pending state", exc_info=True)
                    pending = None
                if pending is None:
                    reason = "interrupt_resume_unavailable"
                elif not pending:
                    # A readable, settled runtime has no target for this answer.
                    reason = "unsupported_interactive_input"
                else:
                    matched = match_answers(cmd.msg.content, pending)
                    if not matched.answers or matched.unmatched:
                        reason = "unsupported_interactive_input"
            if reason is not None:
                # Expected non-admission must not escape and terminate the supervisor.
                cmd.ack.set_exception(build_error(
                    StatusCode.DEEPAGENT_RUNTIME_ERROR,
                    error_msg="Interrupt answer was not admitted.",
                    details={"operation": "interrupt_admission", "reason": reason},
                ))
                return
        seq = self._st.next_seq()
        msg = InboxMessage(
            seq=seq,
            content=cmd.msg.content,
            immediate=cmd.msg.immediate,
            run_context=cmd.msg.run_context,
        )

        phase = self._st.phase
        if phase is HarnessState.IDLE:
            if (
                not isinstance(msg.content, InteractiveInput)
                and self._session is not None
                and any(
                    item.kind == InterruptKind.PERMISSION
                    for item in pending_interrupts(self._session.get_state(INTERRUPTION_KEY))
                )
            ):
                # IDLE can still own a permission interrupt. Ordinary input is
                # a follow-up, not an unaddressed answer to the paused tool.
                self._st.pending_queue.append(msg)
            else:
                active = self._start_round(
                    msg.content,
                    run_context=msg.run_context,
                )
                await self._transition(HarnessState.RUNNING)
                await self._emit_round("started", active.round_id)
        elif phase is HarnessState.RUNNING:
            active = self._st.active
            if msg.immediate and active is not None:
                # Steer the active round via the shared steering queue that the
                # executor drains before the next inner model call.
                try:
                    self._steer_with_follow_ups(msg)
                except Exception as exc:
                    # A rejected input must not terminate the running worker.
                    logger.exception("[NativeHarness] steering admission failed; input remains retryable")
                    if not cmd.ack.done():
                        cmd.ack.set_exception(exc)
                    return
            else:
                # Keep one FIFO for all deferred inputs so different contexts
                # cannot overtake same-context messages queued before them.
                self._st.pending_queue.append(msg)
        elif phase is HarnessState.PAUSING:
            # A cooperative pause is armed: the round ends at its next
            # model-call boundary. Do not steer into a round the user asked to
            # stop — the queue would outlive that round's settle, and the
            # pause branch returns before the steer rescue runs. Queue instead:
            # the round ``resume()`` continues first, and the settle after it
            # admits the input as a follow-up round.
            self._st.pending_queue.append(msg)
        elif phase is HarnessState.PAUSED:
            # Warm/interrupt resume via send bypasses resume(); the spent
            # PAUSE mark must not survive into the resumed round, or a later
            # internal failure would resolve to user_pause.
            clear_cancellation_cause(self.session_id)
            if isinstance(msg.content, InteractiveInput):
                # An interrupt-resume payload drives its own single round; it
                # cannot be steered into a continuation.
                self._st.paused_query = None
                self._st.paused_needs_query_replay = False
                active = self._start_round(
                    msg.content,
                    run_context=msg.run_context,
                )
            else:
                # Warm resume + inject: continue the paused round in place and
                # steer the new content into it (the inner loop drains steering
                # before its next model call). This supersedes the legacy
                # "merge onto paused_query and restart the round", which threw
                # away every iteration the paused round had completed.
                # When iteration 0 rolled back to pre_round_snapshot, the
                # originating user turn was unwound out of context: replay it
                # via DEFAULT so the steered follow-up (e.g. "继续") still has
                # the original prompt in context.
                query = self._st.paused_query or ""
                replay_query = self._st.paused_needs_query_replay and bool(query)
                self._st.paused_query = None
                self._st.paused_needs_query_replay = False
                start_mode = (
                    _StartMode.DEFAULT
                    if replay_query
                    else _StartMode.RESUME_CONTINUATION
                )
                active = self._start_round(
                    query,
                    start_mode,
                    run_context=msg.run_context,
                )
                self._push_steer(
                    msg.content,
                    run_context=msg.run_context,
                )
            await self._transition(HarnessState.RUNNING)
            await self._emit_round("started", active.round_id)
        self._ack(cmd.ack, seq)

    async def _on_abort(self, cmd: _CmdAbort) -> None:
        """Abort the current round; the harness settles to IDLE either way.

        - **immediate=True**: hard-cancel and rewind to the nearest inner
          iteration boundary. An iteration in flight (model call or tools) is
          interrupted; tool side effects already performed are not undone.
        - **immediate=False** (graceful): arm the cooperative stop. If the LLM
          has not started, the loop exits at the next ``before_model_call``;
          otherwise the started iteration (LLM + tools) runs to completion and
          the loop exits at the following model-call boundary.
        """
        if cmd.immediate and (self.merge_follow_ups) and self._session is not None:
            self._drain_follow_ups_discard(self._session)
            if self.leader_stop() is not None:
                await self._session.commit()
        phase = self._st.phase
        if phase is HarnessState.IDLE:
            self._ack(cmd.ack, None)
            return
        if phase is HarnessState.PAUSED:
            self._st.paused_query = None
            self._st.paused_needs_query_replay = False
            await self._transition(HarnessState.IDLE)
            self._ack(cmd.ack, None)
            return

        active = self._st.active
        if active is None:
            await self._transition(HarnessState.IDLE)
            self._ack(cmd.ack, None)
            return

        # An abort supersedes a cooperative pause still waiting for its boundary
        # (phase PAUSING): drop the pause intent and unblock its caller.
        if active.pause_requested:
            active.pause_requested = False
            self._resolve_pause_ack(active)

        if cmd.immediate:
            await self._hard_cancel_round(active)
            await self._rollback_to_snapshot(
                active.last_iter_snapshot or active.pre_round_snapshot,
            )
            if (self.merge_follow_ups) and self._session is not None:
                self._drain_follow_ups_discard(self._session)
            self._reset_coordinator()
            await self._emit_round_aborted(active.round_id, "abort")
            await self._emit_round("aborted", active.round_id)
            self._st.active = None
            await self._transition(HarnessState.IDLE)
            if self.leader_stop() is not None and self._session is not None:
                await self._session.commit()
        else:
            # Graceful: PhaseSnapshotRail force-finishes the loop at a model-call
            # boundary; _on_round_done sees ``graceful_abort`` and goes IDLE
            # without starting a continuation. (The legacy coordinator.request_abort
            # never reached the inner loop, which does not read ``is_aborted``.)
            active.graceful_abort = True
            if phase is HarnessState.PAUSING:
                # It was cooperatively pausing; it is now a graceful abort.
                await self._transition(HarnessState.RUNNING)
        self._ack(cmd.ack, None)

    async def _on_pause(self, cmd: _CmdPause) -> None:
        """Stop at the nearest inner-iteration boundary; stay resumable.

        Two strategies, picked by where the inner loop currently is:

        - **LLM phase** (``model_call_in_flight``): the exec task is parked in
          the model-call await — the only place a hard-cancel can land without
          touching a running tool. Cancel it and rewind to the nearest clean
          boundary (``last_iter_snapshot``, else the pre-round baseline).
        - **tool / boundary phase**: a started iteration must run to completion
          (its tool side effects are irreversible). Arm the cooperative stop and
          defer the ack; ``PhaseSnapshotRail`` force-finishes the loop at the
          next model-call boundary and ``_on_round_done`` settles to PAUSED.

        ``pause_requested`` is armed *before* the hard-cancel, so that if the LLM
        completes while the cancel is being prepared, ``after_model_call`` still
        force-finishes before any tool starts.
        """
        phase = self._st.phase
        if phase is not HarnessState.RUNNING:
            # PAUSING: a cooperative pause is already in flight. PAUSED / IDLE /
            # TERMINATED: nothing to pause.
            self._ack(cmd.ack, None)
            return

        active = self._st.active
        if active is None:
            await self._transition(HarnessState.PAUSED)
            self._ack(cmd.ack, None)
            return

        # Remember the round's originating query: ``resume()`` hands it to the
        # continuation round as ``original_query`` so a task-plan continuation
        # can still reuse it. A batch of follow-ups flattens to its joined text
        # (the continuation appends no user turn, so the seams no longer matter).
        # An InteractiveInput resume payload is single-round and not replayable,
        # so it is not cached.
        self._st.paused_query = _query_text(active.original_query)
        self._st.paused_needs_query_replay = False

        # Arm the cooperative stop first — it is the correctness authority; the
        # hard-cancel below is only a promptness optimisation.
        active.pause_requested = True

        if active.model_call_in_flight:
            rolled_back_to_pre_round = active.last_iter_snapshot is None
            await self._hard_cancel_round(active)
            await self._rollback_to_snapshot(
                active.last_iter_snapshot or active.pre_round_snapshot,
            )
            self._reset_coordinator()
            self._st.paused_needs_query_replay = (
                rolled_back_to_pre_round
                and not active.is_resume_continuation
                and bool(self._st.paused_query)
            )
            # The interrupted iteration's streamed chunks are void: its
            # AssistantMessage never landed in context.
            await self._emit_round_aborted(active.round_id, "pause")
            await self._emit_round("paused", active.round_id)
            self._st.active = None
            await self._transition(HarnessState.PAUSED)
            self._ack(cmd.ack, None)
            return

        # Cooperative: let the in-flight iteration finish. The ack is resolved by
        # ``_on_round_done`` once the round settles at the boundary.
        active.pause_ack = cmd.ack
        await self._transition(HarnessState.PAUSING)

    async def _on_resume(self, cmd: _CmdResume) -> None:
        """Continue a paused round in place, from its preserved context.

        - **warm** (PAUSED): the round stopped at a clean inner-iteration
          boundary and its context is still in memory.
        - **cold** (IDLE + ``cmd.query``): this harness was rebuilt after a stop;
          its context came back from the session checkpoint, and the caller
          supplies the query the pause recorded.

        Either way the continuation round drives the ReAct loop over the existing
        context without appending a new user turn, and keeps that query as
        ``original_query`` so a task-plan continuation can still reuse it.
        """
        if self.leader_stop() is not None:
            self._ack(cmd.ack, None)
            return
        phase = self._st.phase
        if phase is HarnessState.PAUSED:
            query = self._st.paused_query or ""
            replay_query = self._st.paused_needs_query_replay and bool(query)
        elif phase is HarnessState.IDLE and cmd.query is not None:
            query = cmd.query
            replay_query = bool(cmd.replay_query) and bool(query)
        else:
            # Only a paused (warm) or checkpoint-restored (cold) harness resumes.
            self._ack(cmd.ack, None)
            return

        self._st.paused_query = None
        self._st.paused_needs_query_replay = False
        start_mode = (
            _StartMode.DEFAULT
            if replay_query
            else _StartMode.RESUME_CONTINUATION
        )
        active = self._start_round(query, start_mode)
        await self._transition(HarnessState.RUNNING)
        await self._emit_round("started", active.round_id)
        self._ack(cmd.ack, None)

    async def _on_round_done(self, cmd: _CmdRoundFinished) -> None:
        """Settle a finished round, always resolving a deferred pause ack.

        A cooperative (tool-phase) pause defers its ack until the round settles.
        Resolve it on every path — paused, graceful, crashed — so a ``pause()``
        caller never blocks forever.
        """
        active = self._st.active
        if active is None or active.round_id != cmd.round_id:
            # Already superseded by an abort/pause that cancelled this round.
            return
        try:
            await self._settle_round_done(active, cmd)
        finally:
            self._resolve_pause_ack(active)

    def _resolve_pause_ack(self, active: ActiveRound) -> None:
        """Resolve a deferred cooperative-pause ack, if one is pending."""
        ack = active.pause_ack
        if ack is None:
            return
        active.pause_ack = None
        self._ack(ack, None)

    async def _settle_round_done(
        self,
        active: ActiveRound,
        cmd: _CmdRoundFinished,
    ) -> None:
        """Round finished naturally; reuse DeepAgent's multi-round decision.

        Mirrors the per-round tail of ``DeepAgent._run_task_loop``: advance the
        coordinator, persist its stop-condition state, then decide the next
        action with the same priority — cooperative pause, else interrupt/abort
        stop, else follow-up, else remaining task-plan tasks, else IDLE.
        """
        was_graceful = active.graceful_abort
        is_resume = isinstance(active.original_query, InteractiveInput)
        # Keep structured task failures separate from runtime crashes. A task
        # failure has already reported its outcome and may have queued a retry
        # follow-up; only a harness-level crash means the consumed inbound query
        # could be lost and therefore needs the one-shot replay below.
        result_error = (cmd.result or {}).get("error")
        task_failed = bool(result_error) and result_error not in ("cancelled", "no active round")
        runtime_crashed = cmd.error is not None
        self._st.active = None

        # Cooperative pause settled: the loop force-finished at a clean inner
        # iteration boundary, so context is already there — no rollback, and no
        # coordinator advance (this round was suspended, not completed). Queued
        # follow-ups are preserved for the round that ``resume()`` continues.
        if active.pause_requested and not runtime_crashed and not task_failed:
            await self._emit_round("paused", cmd.round_id)
            await self._transition(HarnessState.PAUSED)
            return

        if cmd.error is not None:
            logger.error(
                "[NativeHarness] round_id=%s ended with error: %r",
                cmd.round_id,
                cmd.error,
            )
            await self._emit_round("failed", cmd.round_id, cmd.result)
        elif task_failed:
            # Structured task failures are terminal for this round, but retry
            # policy belongs to the queued follow-up/StreamController path.
            await self._emit_round("failed", cmd.round_id, cmd.result)
        else:
            await self._emit_round("finished", cmd.round_id, cmd.result)

        session = self._session
        coordinator = self.loop_coordinator
        if session is None or coordinator is None:
            await self._transition(HarnessState.IDLE)
            return

        # Advance coordinator + persist stop-condition state (as _run_task_loop).
        coordinator.increment_iteration()
        if cmd.result is not None:
            coordinator.set_last_result(cmd.result)
        st = self.load_state(session)
        st.stop_condition_state = coordinator.get_state()
        self.save_state(session, st)

        # Graceful abort: the round finished; the user asked to stop. Drop any
        # queued follow-ups and go IDLE.
        if was_graceful or self.leader_stop() is not None:
            self._drain_follow_ups_discard(session)
            await self._transition(HarnessState.IDLE)
            return

        # Runtime crash: the round died without
        # consuming its inbound query, and that message was already marked
        # read at deliver time — no poll will ever re-deliver it. Retry the
        # query once on a fresh round so the message is not silently lost; a
        # second abnormal death gives up loudly so a deterministic failure
        # cannot loop forever. Handled before the is_aborted check below: a
        # kill path may set coordinator.is_aborted as a side effect, which
        # must not be read as a user abort — reset it either way so the next
        # round starts clean. An InteractiveInput query (interrupt resume) is
        # not replayable, so it goes straight to the give-up branch.
        if runtime_crashed:
            self._reset_coordinator()
            death_reason = cmd.error
            replayable = not isinstance(active.original_query, InteractiveInput)
            if replayable and not active.failure_retry:
                logger.warning(
                    "[NativeHarness] round_id=%s died abnormally (%s); "
                    "retrying its query once on a new round",
                    cmd.round_id,
                    death_reason,
                )
                nxt = self._start_round(active.original_query, _StartMode.FAILURE_RETRY)
                await self._emit_round("started", nxt.round_id)
                return
            logger.warning(
                "[NativeHarness] round_id=%s died abnormally (%s)%s; "
                "giving up on its query and going idle",
                cmd.round_id,
                death_reason,
                " again after a retry" if active.failure_retry else "",
            )
            # Give-up is the retry-exhausted exit: surface the death cause on
            # the round channel so the stream controller can report it onward
            # (fatal failures reach the leader mailbox exactly once). The
            # result mirrors the task_failed shape (result_type=error) plus a
            # failure_kind marker distinguishing crash deaths from structured
            # task failures, which already have their own reporting path.
            await self._emit_round(
                "failed",
                cmd.round_id,
                {
                    "result_type": "error",
                    "error": str(death_reason),
                    "failure_kind": "round_died",
                },
            )
            await self._transition(HarnessState.IDLE)
            return

        result_type = (cmd.result or {}).get("result_type")
        if result_type == "interrupt" or coordinator.is_aborted:
            await self._transition(HarnessState.IDLE)
            return

        # Rescue steers that landed after the ReAct loop's final queue check
        # but before this settle: the mailbox already marked them read, so no
        # poll would ever re-deliver them, and without this hand-off nothing
        # else starts a round. Follow-ups get the same rescue via
        # ``_drain_pending_follow_ups``; this closes the symmetric hole on
        # the steering queue, where a team relay would otherwise stall with
        # the stranded baton message consumed but never delivered.
        # Appended after whatever already queued: the steer arrived later than
        # any earlier deferred input, and the follow-up admission below keeps
        # the queue's own FIFO within one batch.
        rescued = self._rescue_unconsumed_steers()
        if rescued:
            logger.info(
                "[NativeHarness] round_id=%s rescued %s unconsumed steer(s) into follow-up admission",
                cmd.round_id,
                len(rescued),
            )
            for item in rescued:
                content = item.content if isinstance(item, SteeringInput) else str(item)
                run_context = item.run_context if isinstance(item, SteeringInput) else None
                self._st.pending_queue.append(InboxMessage(
                    seq=self._st.next_seq(),
                    content=content,
                    immediate=False,
                    run_context=run_context,
                ))

        # Decision priority (matches _run_task_loop):
        #   follow-up (external immediate=False sends) > remaining task-plan task.
        if self._st.pending_queue:
            content, run_context = self._drain_pending_messages()
            self._record_completed_turn_fork(session, cmd.result)
            nxt = self._start_round(
                content,
                _StartMode.FOLLOW_UP,
                run_context=run_context,
            )
            await self._emit_round("started", nxt.round_id)
            return
        follow_ups = self._drain_pending_follow_ups(session)
        if follow_ups is not None:
            self._record_completed_turn_fork(session, cmd.result)
            nxt = self._start_round(follow_ups, _StartMode.FOLLOW_UP)
            await self._emit_round("started", nxt.round_id)
            return

        # A resume round has single-round semantics: it must not continue the
        # task plan using its InteractiveInput query (that would re-resume an
        # already-cleared interrupt). Settle to IDLE; any follow-up queued above
        # still ran first.
        if is_resume:
            self._record_completed_turn_fork(session, cmd.result)
            await self._transition(HarnessState.IDLE)
            return

        # An unfinished goal outranks idling and the task-plan continuation,
        # but never queued input: everything above already ran first.
        goal_round = await self._start_goal_round_if_ready(
            reopen_blocked=active.run_kind is not RunKind.GOAL,
        )
        if goal_round is not None:
            # The goal attempt is a new turn: freeze the answered one first.
            self._record_completed_turn_fork(session, cmd.result)
            await self._emit_round("started", goal_round.round_id)
            return

        # A continuation round that resumed a paused InteractiveInput round has
        # no replayable query, so there is nothing to drive a task-plan
        # continuation with.
        if not is_resume and self._has_remaining_tasks(session) and active.original_query:
            nxt = self._start_round(active.original_query, _StartMode.CONTINUES_TURN)
            await self._emit_round("started", nxt.round_id)
            return

        self._record_completed_turn_fork(session, cmd.result)
        await self._transition(HarnessState.IDLE)

    # ------------------------------------------------------------------
    # Goal support
    # ------------------------------------------------------------------

    def enable_goal(
        self,
        stop_config: GoalStopConfig,
        *,
        ready: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        """Turn on goal support for this harness. Call before ``start``.

        With a goal active the harness no longer goes idle while the goal is
        unfinished: when a round settles and no queued input is waiting, it
        starts a goal attempt instead. Whoever owns the work sets and clears
        the goal through ``goal_manager``.

        Args:
            stop_config: Stop policy for goal attempts (assessment strategy and
                hard limits).
            ready: Optional precondition checked before every attempt. An
                attempt starts only when it returns True; a host whose
                precondition becomes true later calls ``nudge_goal``.
        """
        self._goal_stop_config = stop_config
        self._goal_ready = ready

    def nudge_goal(self) -> None:
        """Ask the supervisor to re-check whether a goal attempt should start.

        Only an idle harness acts on it; a running round makes the same check
        when it settles. Safe to call from any task, and a no-op when goal
        support is off.
        """
        if self.goal_manager is None:
            return
        self._control.put_nowait(_CmdGoalWork())

    async def _setup_goal(self, session: Session, stop_config: GoalStopConfig) -> None:
        """Build the goal manager on this session and bind the completion rail."""
        language = self._goal_prompt_language()
        if self._task_completion_rail is None:
            await self.register_rail(TaskCompletionRail(goal_language=language))
        self.goal_manager = GoalManager(
            store=SessionGoalStore(session),
            event_manager=self._event_manager,
            control_lock=self._interaction_control_lock,
            # Output is the harness's own stream and outlives every round, so
            # there is no reader lease to wait for.
            has_output_stream=lambda: True,
            cancel_active_round=self._leave_goal_round_running,
            emit_event=self._emit_goal_event,
            notify_work=self.nudge_goal,
            language=language,
        )
        rail = self._task_completion_rail
        if isinstance(rail, TaskCompletionRail):
            rail.set_goal_manager(self.goal_manager, stop_config=stop_config)
            init_rail(rail, self)

    @staticmethod
    async def _leave_goal_round_running(**_: Any) -> None:
        """Let a goal attempt finish after its goal was replaced or cleared.

        The attempt's assessment is discarded on its own — it no longer matches
        the stored record — so cancelling adds nothing, and an abort here would
        also throw away the input queued behind the round.
        """

    def _emit_goal_event(self, event: InteractionEvent) -> None:
        """Forward a goal-record change onto the harness event bus."""
        if event.type is not InteractionEventType.GOAL_UPDATED:
            return
        goal = event.payload.get("goal")
        task = asyncio.create_task(
            self._events.trigger(_EVENT_GOAL, goal=goal),
            name="native_harness_goal_event",
        )
        self._goal_event_tasks.add(task)
        task.add_done_callback(self._goal_event_tasks.discard)

    async def _on_goal_work(self) -> None:
        """Start a goal attempt from idle when one is due."""
        if self._st.phase is not HarnessState.IDLE:
            return
        goal_round = await self._start_goal_round_if_ready()
        if goal_round is None:
            return
        await self._transition(HarnessState.RUNNING)
        await self._emit_round("started", goal_round.round_id)

    async def _start_goal_round_if_ready(self, *, reopen_blocked: bool = False) -> ActiveRound | None:
        """Start the next goal attempt, if the goal is active and may run.

        Args:
            reopen_blocked: Reopen a blocked goal first. Set when the round
                that just settled served outside input: a blocked goal waits
                for exactly that, and the input may have unblocked it. Never
                set after a goal attempt, or a goal would unblock itself.

        Returns:
            The started goal round, or None when no attempt is due. The caller
            announces the round and must not go idle.
        """
        if self.leader_stop() is not None:
            return None
        manager = self.goal_manager
        session = self._session
        if manager is None or session is None:
            return None
        if self._goal_ready is not None and not await self._goal_ready():
            return None
        if reopen_blocked:
            record = manager.peek()
            if record is not None and record.status is GoalStatus.BLOCKED:
                await manager.resume()
        async with self._interaction_control_lock:
            manager.ensure_active_goal_work_locked()
            work = self._event_manager.next_work()
        if work is None:
            return None
        # Rounds are serialized by this supervisor, so the event manager's
        # in-flight bookkeeping has nothing to add; clear it at once or the
        # same goal generation could never queue its continuation.
        self._event_manager.mark_started(work)
        self._event_manager.mark_finished(work)
        goal_id = str(work.context["goal_id"])
        revision = int(work.context["revision"])
        started = await manager.begin_attempt(goal_id=goal_id, revision=revision)
        if started is None:
            return None
        return self._start_round(
            str(work.inputs["query"]),
            run_kind=RunKind.GOAL,
            run_context=RunContext(
                session_id=session.get_session_id(),
                extra={"goal_id": goal_id, "revision": revision},
            ),
        )

    def _record_completed_turn_fork(self, session: Session, result: dict | None) -> None:
        """Freeze an answered turn before the next turn can modify its context."""
        if not self.track_completed_turn_fork or not result:
            return
        if result.get("result_type") != "answer" or result.get("error"):
            return
        try:
            snapshot = ForkContext.from_agent(self, session_id=session.get_session_id())
            if not snapshot.is_empty():
                session.update_state({_COMPLETED_TURN_FORK_KEY: snapshot.messages})
        except Exception:
            logger.warning("[NativeHarness] Could not capture the completed turn for fork", exc_info=True)

    def _drain_pending_messages(
        self,
    ) -> tuple[str | list[str] | InteractiveInput, RunContext | None]:
        """Drain the next FIFO batch without crossing invocation contexts."""
        message = self._st.pending_queue.popleft()
        content = message.content
        if not isinstance(content, str):
            return content, message.run_context

        batch = [content]
        while self._st.pending_queue:
            next_message = self._st.pending_queue[0]
            if next_message.run_context != message.run_context:
                break
            if not isinstance(next_message.content, str):
                break
            batch.append(next_message.content)
            self._st.pending_queue.popleft()
        if len(batch) == 1:
            return content, message.run_context
        return batch, message.run_context

    async def _on_stop(self, cmd: _CmdStop) -> None:
        """Terminal cleanup: cancel active round, transition TERMINATED.

        The controller teardown + output stream close happen in ``stop()``
        after the supervisor exits; the forwarder then emits the ``_END``
        sentinel.
        """
        active = self._st.active
        if active is not None:
            await self._hard_cancel_round(active)
            self._st.active = None
        self._st.paused_query = None
        self._st.paused_needs_query_replay = False
        await self._transition(HarnessState.TERMINATED)
        self._ack(cmd.ack, None)

    # ------------------------------------------------------------------
    # Round driver (organised for stage-2 _RoundDriver extraction)
    # ------------------------------------------------------------------
    #
    # The methods below form the round-driving core a future StreamController
    # could reuse: _start_round (begin), _run_round (drive one round through the
    # task loop), _hard_cancel_round (stop scheduler task + wait), and the
    # snapshot/rollback pair. They are kept as cohesive methods rather than a
    # separate class for now to avoid speculative abstraction; the seam is
    # documented so stage 2 can lift them out without reshaping callers.

    def _start_round(
        self,
        query: "str | list[str] | InteractiveInput",
        mode: _StartMode = _StartMode.DEFAULT,
        *,
        run_context: RunContext | None = None,
        run_kind: RunKind | None = None,
    ) -> ActiveRound:
        """Create an ActiveRound (with a pre-round baseline snapshot) and schedule it.

        ``PhaseSnapshotRail`` locates this round through the harness back-ref
        (``harness._st.active``), which is valid from the TaskScheduler exec task
        where the inner loop runs — unlike a ContextVar set here.

        The round also resolves its trajectory turn. An execution keeps the
        member's latest turn for a resume continuation, an ``InteractiveInput``
        answer, a failure retry, or an explicit turn continuation, and opens a
        new one otherwise (idle start or follow-up batch). A steer never reaches
        here: it joins the running execution.

        Args:
            query: Query to drive this round. A list is a batch of follow-ups
                drained together, handed over unjoined so the inner agent's
                ON_USER_MESSAGE rails see the individual inputs.
            mode: The mutually exclusive start behavior for this execution.
            run_context: Request-local context propagated into the model loop.
            run_kind: Execution kind handed to the task loop; ``RunKind.GOAL``
                for a goal attempt, None for an ordinary round.
        """
        round_id = self._st.next_round_id()
        task_id = uuid.uuid4().hex
        pre_round = capture_snapshot(self, self._session, index=0)
        keeps_turn = (
            mode
            in {
                _StartMode.CONTINUES_TURN,
                _StartMode.FAILURE_RETRY,
                _StartMode.RESUME_CONTINUATION,
            }
            or isinstance(query, InteractiveInput)
        )
        turn, turn_opened = resolve_member_turn(self._session, continues_turn=keeps_turn)

        active = ActiveRound(
            round_id=round_id,
            task_id=task_id,
            original_query=query,
            deep_agent=self,
            task=None,  # type: ignore[arg-type]  # assigned right after create_task
            steering_queue=asyncio.Queue(),
            turn=turn,
            run_context=run_context,
            run_kind=run_kind,
            turn_opened=turn_opened,
            failure_retry=mode is _StartMode.FAILURE_RETRY,
            is_resume_continuation=mode is _StartMode.RESUME_CONTINUATION,
            pre_round_snapshot=pre_round,
        )

        execution = self._ensure_interaction_trajectory_execution(self._session)
        suppress_key = self._trajectory_subject_key(self._session) if execution is None else None

        async def _runner() -> None:
            with trajectory_producer(execution, suppress_key=suppress_key):
                await self._run_round(
                    active,
                    mode is _StartMode.FOLLOW_UP,
                    mode is _StartMode.RESUME_CONTINUATION,
                )

        task = asyncio.create_task(_runner(), name=f"native_harness_round[{round_id}]")
        active.task = task
        self._st.active = active
        logger.info(
            "[NativeHarness] round_id=%s started query=%r follow_up=%s turn=%s opened=%s",
            round_id,
            str(query)[:120],
            mode is _StartMode.FOLLOW_UP,
            turn.turn_number,
            turn_opened,
        )
        return active

    async def _run_round(
        self,
        active: ActiveRound,
        is_follow_up: bool,
        resume_continuation: bool = False,
    ) -> None:
        """Drive one outer round through the task-loop kernel.

        Submits the round under ``active.task_id`` so an immediate abort can
        cancel the scheduler task running ``react_agent.invoke``; awaits the
        round result; writes it to the stream. On cancellation (immediate
        abort / pause) the CancelledError propagates so the wait unwinds; a
        ``_CmdRoundFinished`` is always posted so the supervisor can transition.

        Args:
            active: The round being driven.
            is_follow_up: Whether this round is a follow-up continuation.
            resume_continuation: Whether this round continues a paused round's
                preserved context (the inner loop appends no new user turn).
        """
        error: BaseException | None = None
        result: dict | None = None
        slow_log_task = (
            asyncio.create_task(
                self._log_slow_round_until_done(active),
                name=f"native_harness_slow_round_log[{active.round_id}]",
            )
            if self._slow_round_log_after_seconds is not None
            else None
        )
        # Per-round BEFORE/AFTER_INVOKE lifecycle. The supervisor drives outer
        # rounds directly (bypassing DeepAgent.invoke), so the invoke-level
        # callbacks have no other firing site here — each outer round is one
        # logical invoke. The task-iteration callbacks still fire independently
        # inside the shared TaskLoopEventExecutor; this wraps a separate ctx.
        inv_inputs = InvokeInputs(
            query=active.original_query,
            conversation_id=self._session.get_session_id(),
            run_kind=active.run_kind,
            run_context=active.run_context,
        )
        ctx = AgentCallbackContext(agent=self, inputs=inv_inputs, session=self._session)
        try:
            await self._commit_opened_turn(active)
            async with ctx.lifecycle(
                AgentCallbackEvent.BEFORE_INVOKE,
                AgentCallbackEvent.AFTER_INVOKE,
            ):
                await self.loop_controller.submit_round(
                    self._session,
                    active.original_query,
                    is_follow_up=is_follow_up,
                    task_id=active.task_id,
                    turn_number=active.turn.turn_number,
                    resume_continuation=resume_continuation,
                    run_kind=active.run_kind,
                    run_context=active.run_context,
                    trajectory_key=self._trajectory_subject_key(self._session),
                )
                result = await self.loop_controller.wait_round_completion()
                # Control results must never be streamed as answers:
                # - {"error": "cancelled" / "no active round"} when the wait
                #   itself was cancelled (an immediate abort or an LLM-phase
                #   pause cancels this wait task and the handler swallows the
                #   CancelledError). Those rounds emit their own round_aborted
                #   marker.
                # - the cooperative-stop payload, produced when a pause or a
                #   graceful abort force-finishes the inner loop at an iteration
                #   boundary: it carries no answer.
                await self._persist_and_write_round_result(result)
                # Expose the round result to AFTER_INVOKE rails (fired in the
                # lifecycle's finally). Control results carry no real answer, so
                # leave result as None for them.
                inv_inputs.result = None if self._is_control_result(result) else result
        except asyncio.CancelledError:
            logger.info("[NativeHarness] round_id=%s cancelled", active.round_id)
            raise
        except Exception as exc:  # noqa: BLE001 - reported via control channel
            logger.exception("[NativeHarness] round_id=%s crashed", active.round_id)
            error = exc
        finally:
            if slow_log_task is not None:
                await self._cancel_slow_log_task(slow_log_task)
            await self._control.put(
                _CmdRoundFinished(
                    round_id=active.round_id,
                    error=error,
                    result=result,
                ),
            )

    async def _commit_opened_turn(self, active: ActiveRound) -> None:
        """Checkpoint the advanced turn counter before an opening round runs.

        ``_start_round`` only stages the new turn in session state. Without a
        commit a process that dies mid-round would restart from the previous
        counter and hand the next turn a number this one already used. A
        failed commit is logged and ignored: the member's work matters more
        than its turn numbering.

        Args:
            active: The round about to run.
        """
        if not active.turn_opened or self._session is None:
            return
        try:
            await self._session.commit()
        except Exception:
            logger.debug(
                "[NativeHarness] round_id=%s turn state commit failed",
                active.round_id,
                exc_info=True,
            )

    async def _persist_and_write_round_result(self, result: Any) -> None:
        """Persist interrupt state before exposing its resumable UI payload."""
        if self._is_control_result(result):
            return
        if (
            isinstance(result, dict)
            and result.get("result_type") == "interrupt"
            and self._session is not None
        ):
            await self._session.commit_interrupt()
        await self._write_round_result_to_stream(result, self._session)

    @staticmethod
    def _is_control_result(result: Any) -> bool:
        """Whether a round result is a control signal rather than a real answer.

        Control results must not be streamed: an ``{"error": ...}`` dict from a
        cancelled wait, and the cooperative-stop payload that a pause / graceful
        abort force-finishes the inner loop with.
        """
        if not isinstance(result, dict):
            return False
        return bool(result.get("error")) or result.get("result_type") == COOPERATIVE_STOP_TYPE

    async def _log_slow_round_until_done(self, active: ActiveRound) -> None:
        """Log non-terminal slow-round warnings until the round task finishes."""
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        threshold = self._slow_round_log_after_seconds
        if threshold is None:
            return
        await asyncio.sleep(threshold)
        while True:
            elapsed = loop.time() - started_at
            logger.warning(
                "[NativeHarness] slow round: round_id=%s task_id=%s session_id=%s elapsed=%.3fs state=%s query=%r",
                active.round_id,
                active.task_id,
                self.session_id,
                elapsed,
                self.state.value,
                str(active.original_query)[:120],
            )
            await asyncio.sleep(_SLOW_ROUND_REPEAT_LOG_INTERVAL_SECONDS)

    @staticmethod
    async def _cancel_slow_log_task(task: asyncio.Task) -> None:
        """Cancel a slow-round logger task and swallow its cancellation."""
        if task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _hard_cancel_round(self, active: ActiveRound) -> None:
        """Hard-cancel a round: stop the scheduler task, then the wait task.

        The real LLM/tool work runs inside the TaskScheduler's own task under
        ``active.task_id`` (``submit_round`` waits only until the input handler
        registers the task, then returns; the work itself keeps running in the
        scheduler task). So we MUST cancel that scheduler task first (which
        fires ``executor.cancel`` → ``coordinator.request_abort`` + cancels the
        exec task → ``invoke``'s CancelledError handler clears the current
        round). Only then cancel the supervisor's ``_run_round`` task that is
        blocked on ``wait_round_completion``.

        Args:
            active: The round to cancel.
        """
        controller = self.loop_controller
        if controller is not None and controller.task_scheduler is not None:
            try:
                await controller.task_scheduler.cancel_task(active.task_id)
            except Exception:
                logger.exception(
                    "[NativeHarness] cancel_task failed for round_id=%s",
                    active.round_id,
                )
        await self._cancel_round_task(active)

    @staticmethod
    async def _cancel_round_task(active: ActiveRound) -> None:
        """Cancel the ``_run_round`` task (blocked on wait) and await it.

        Swallows the round task's own CancelledError, but re-raises if the
        supervisor itself is being cancelled (so shutdown propagates and the
        supervisor never becomes un-cancellable).
        """
        task = active.task
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
        except Exception:
            logger.debug(
                "[NativeHarness] round task raised during cancel",
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Task-loop bridge helpers
    # ------------------------------------------------------------------

    def _steer_with_follow_ups(self, msg):
        # The supervisor already owns and serializes this FIFO. Keep its inputs
        # until steering succeeds; no mailbox writes or second receipt protocol.
        if not self.merge_follow_ups or not isinstance(msg.content, str):
            self._push_steer(msg.content, run_context=msg.run_context)
            return
        if msg.run_context is None:
            for content in self._drain_pending_follow_ups(self._session) or []:
                self._st.pending_queue.append(InboxMessage(
                    seq=self._st.next_seq(), content=content, immediate=False,
                ))
        queued = []
        for item in self._st.pending_queue:
            if item.run_context != msg.run_context or not isinstance(item.content, str):
                break
            queued.append(item)
        if queued:
            content = follow_up_context([item.content for item in queued], msg.content)
            if not self._push_steer(content, run_context=msg.run_context):
                raise RuntimeError("Steering input queue is unavailable")
            for _ in queued:
                self._st.pending_queue.popleft()
            return
        if not self._push_steer(msg.content, run_context=msg.run_context):
            raise RuntimeError("Steering input queue is unavailable")

    def _push_steer(
        self,
        content: str,
        *,
        run_context: RunContext | None = None,
    ) -> bool:
        """Report acceptance into the shared queue, not model consumption."""
        handler = self.event_handler
        if handler is not None and handler.interaction_queues is not None:
            handler.interaction_queues.push_steer(
                SteeringInput(
                    content=content,
                    run_context=run_context,
                )
            )
            return True
        return False

    def _rescue_unconsumed_steers(self) -> list[str | SteeringInput]:
        """Drain steers never delivered to a model call, oldest first.

        Safe only on the supervisor task (round settle): ``_push_steer`` writes
        from the same task, and the inner loop that drains the queue per model
        call has already exited with the round. Used by ``_settle_round_done``
        to hand late steers to the follow-up admission; the cooperative-pause
        branch returns before that point, so steers queued under a pause stay
        in the shared queue for the round ``resume()`` continues.
        """
        controller = self.loop_controller
        return controller.drain_steering() if controller is not None else []

    def _drain_pending_follow_ups(self, session: Session) -> list[str] | None:
        """Drain every queued follow-up as the next round's batch of inputs.

        Mirrors ``_run_task_loop`` in draining ``LoopQueues.follow_up`` into
        ``DeepAgentState.pending_follow_ups`` first, so a follow-up that landed
        while the round was finishing is not left behind.

        All of them then drive **one** round, the way the steering queue already
        drives one model call with everything it drained. Running one round per
        follow-up made the two queues behave differently for no reason, and the
        difference was expensive: everything that piled up while the member was
        busy got a full model round of its own, and the member acted on the
        oldest entry while the newer ones sat waiting behind it. For inputs that
        supersede each other -- a task board is a full survey, stale the moment
        the next one is rendered -- that means acting on a board that is already
        wrong.

        The batch stays a **list** rather than being joined here: the inner
        agent joins it, and only after ON_USER_MESSAGE rails have seen the
        individual inputs and had their chance to drop the superseded ones.
        Joining early would leave them a blob to parse.

        Args:
            session: Session holding the persisted follow-up queue.

        Returns:
            The queued inputs, oldest first, or None when nothing is pending.
        """
        controller = self.loop_controller
        new_follow_ups = controller.drain_follow_up() if controller is not None else []
        st = self.load_state(session)
        if new_follow_ups:
            st.pending_follow_ups.extend(new_follow_ups)
        if not st.pending_follow_ups:
            return None
        batch = list(st.pending_follow_ups)
        st.pending_follow_ups.clear()
        self.save_state(session, st)
        return batch

    def _drain_follow_ups_discard(self, session: Session) -> None:
        """Drop all queued follow-ups (LoopQueues + state) on graceful stop.

        A steer stranded by the same stop is dropped with them: the user asked
        to stop, so no unconsumed steering message may drive a later round.
        """
        self._st.pending_queue.clear()
        controller = self.loop_controller
        if controller is not None:
            controller.drain_follow_up()
            controller.drain_steering()
        st = self.load_state(session)
        if st.pending_follow_ups:
            st.pending_follow_ups.clear()
            self.save_state(session, st)

    def _reset_coordinator(self) -> None:
        """Reset the coordinator after a hard cancel.

        Required across rounds: ``executor.cancel`` set ``is_aborted`` via
        ``coordinator.request_abort()``; without resetting it the next round's
        continuation check would see a permanently-aborted coordinator.
        """
        coordinator = self.loop_coordinator
        if coordinator is not None:
            coordinator.reset()

    async def _forward_outputs(self) -> None:
        """Pump session stream chunks into the output queue for the harness life.

        Runs until ``stop()`` closes the session stream (END_FRAME ends the
        iterator), then emits the ``_END`` sentinel so ``outputs()`` terminates.
        """
        # CancelledError is BaseException (not Exception) on py3.8+, so the broad
        # ``except Exception`` below never catches it — cancellation propagates
        # naturally while ``finally`` still emits the _END sentinel.
        try:
            async for chunk in self._session.stream_iterator():
                await self._st.output_queue.put(chunk)
        except Exception:
            logger.exception("[NativeHarness] output forwarder crashed")
        finally:
            await self._st.output_queue.put(_END)

    async def _emit_round_aborted(self, round_id: int, kind: str) -> None:
        """Emit a marker chunk so consumers know prior chunks of this round are void.

        immediate abort / pause roll back internal state, but chunks already
        forwarded to the consumer cannot be recalled. This marker lets a
        consumer discard the aborted round's output.
        """
        await self._st.output_queue.put(
            OutputSchema(
                type="round_aborted",
                index=0,
                payload={"round_id": round_id, "kind": kind},
            ),
        )

    # ------------------------------------------------------------------
    # Rollback
    # ------------------------------------------------------------------

    async def _rollback_to_snapshot(self, snapshot: SafeStateSnapshot | None) -> None:
        """Restore context messages + DeepAgentState to the given snapshot.

        Both capture and restore use ``with_history=False`` so only the
        current-round message segment is rewound; the persisted history segment
        is preserved. When ``snapshot`` is None, fall back to
        ``clear_context_messages`` (drops the in-progress round, keeps history).
        """
        if self._session is None or self.react_agent is None:
            return
        react = self.react_agent
        context = react.context_engine.get_context(
            session_id=self._session.get_session_id(),
        )

        if snapshot is not None and context is not None:
            context.set_messages(list(snapshot.context_messages), with_history=False)
            try:
                restored_state = DeepAgentState.from_session_dict(snapshot.deep_agent_state)
            except Exception:
                logger.exception(
                    "[NativeHarness] failed to deserialize DeepAgentState; "
                    "skipping state rollback",
                )
            else:
                self.save_state(self._session, restored_state)
            logger.info(
                "[NativeHarness] rolled back to iteration=%s msgs=%s",
                snapshot.iteration_index,
                len(snapshot.context_messages),
            )
        else:
            try:
                await react.clear_context_messages(
                    session_id=self._session.get_session_id(),
                )
            except Exception:
                logger.exception(
                    "[NativeHarness] clear_context_messages failed during rollback",
                )
            logger.info("[NativeHarness] no snapshot; cleared current-round messages")

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------

    async def _transition(self, new_phase: HarnessState) -> None:
        """Update phase, log, and fire ``harness.state``; single-writer invariant.

        Fired inside the supervisor coroutine so observers see transitions in the
        exact order they happen. ``trigger`` swallows callback exceptions, so a
        misbehaving subscriber cannot crash the supervisor.

        Args:
            new_phase: The phase to transition into; a no-op when unchanged.
        """
        old_phase = self._st.phase
        if old_phase is new_phase:
            return
        logger.info(
            "[NativeHarness] phase %s -> %s",
            old_phase.value,
            new_phase.value,
        )
        self._st.phase = new_phase
        if new_phase is HarnessState.IDLE:
            self._release_idle_trajectory(self._interaction_trajectory_execution)
        await self._events.trigger(
            _EVENT_STATE,
            old=old_phase,
            new=new_phase,
            session_id=self.session_id,
        )

    def _release_idle_trajectory(self, execution: TrajectoryExecution | None) -> None:
        if execution is None or execution != self._interaction_trajectory_execution:
            return
        if self._st.phase is not HarnessState.IDLE or self._st.active is not None or self._st.pending_queue:
            return
        if self._has_pending_session_spawn():
            return
        runtime = self._async_tool_runtime
        if runtime is not None and runtime.has_trajectory_tasks(execution):
            return
        self._finish_interaction_trajectory_execution(execution)

    async def _emit_round(
        self,
        event: str,
        round_id: int,
        result: dict | None = None,
    ) -> None:
        """Fire ``harness.round`` for a round lifecycle transition.

        Args:
            event: One of ``started`` / ``finished`` / ``aborted`` / ``paused`` /
                ``failed``.
            round_id: The round this event concerns.
            result: The round result dict for ``finished``; None otherwise.
        """
        await self._events.trigger(
            _EVENT_ROUND,
            kind=event,
            round_id=round_id,
            result=result,
        )
