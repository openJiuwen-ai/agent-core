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
import inspect
import time
import uuid
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error, raise_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.security.pii_mask import pii_preview
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
from openjiuwen.core.session.agent import Session
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.stream import OutputSchema
from openjiuwen.core.single_agent.interrupt.state import INTERRUPTION_KEY
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    InvokeInputs,
)
from openjiuwen.harness.task_loop.loop_queues import DeferredInput
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.state import DeepAgentState
from openjiuwen.agent_teams.harness.control import (
    _CmdAbort,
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
    ActiveRound,
    HarnessInternalState,
    HarnessState,
    InboxMessage,
    SafeStateSnapshot,
    SystemText,
)

if TYPE_CHECKING:
    from openjiuwen.agent_teams.schema.build_context import BuildContext
    from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
    from openjiuwen.core.single_agent.rail.base import AgentRail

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
_EVENT_NAMESPACE = "native_harness"
_SLOW_ROUND_REPEAT_LOG_INTERVAL_SECONDS = 600.0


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


def _is_user_direct_text(content: Any) -> bool:
    """用户直接输入的纯文本——区别于系统注入。

    判定优先级：
    1. ``SystemText`` 显式标记（异步工具完成/spawn 摘要/重试重驱/调度器
       摘要与升级/可靠性通报）→ 系统；
    2. 非 str（``DeferredInput``/``GodViewMessage`` 等类型化输入）→ 系统；
    3. ``<team-event`` 包装（看板事件）→ 系统；
    4. ``<team-inbound`` 包装按发件人分化（``inbound_render.render_inbound``
       的信封）：``from="user"``（用户经邮箱直发）→ 用户，其余 → 系统；
    5. 其余裸 str → 用户。
    """
    if isinstance(content, SystemText):
        return False
    if not isinstance(content, str):
        return False
    head = content.lstrip()[:160]
    if head.startswith("<team-event"):
        return False
    if head.startswith("<team-inbound"):
        # 属性在前 ~160 字符内必现（render_inbound 的信头顺序
        # from/message_id/type/time，from 为首个属性）
        from_idx = head.find('from="')
        if from_idx >= 0:
            value = head[from_idx + 6: head.find('"', from_idx + 6)]
            return value == "user"
        return False
    return True


async def _grant_budget_wrap_up_round(
        *,
        active: Any,
        cmd: Any,
        rail: Any,
        session: Any,
        drain_follow_ups: Any,
        start_round: Any,
        emit_round: Any,
        loop_controller: Any,
) -> bool:
    """Grant the dedicated budget wrap-up round when one is owed.

    This MUST run before the follow-up drain in ``_settle_round_done``: team
    rounds almost always have queued task-board events, and draining them
    first starts an ordinary follow-up round, starving the wrap-up grant —
    the leader then answers the board instead of summarizing and its end
    frame is tagged as the budget terminal.

    ``drain_follow_ups`` / ``start_round`` / ``emit_round`` are bound
    callbacks supplied by the caller: this module-level helper must not
    reach into the harness's protected members itself.

    Returns:
        True when the wrap-up round was started (caller returns immediately).
    """
    if rail is None or not getattr(rail, "budget_wrap_up_pending", False):
        return False
    original_query = getattr(active, "original_query", None)
    if not original_query:
        return False
    if isinstance(original_query, InteractiveInput):
        # Resume rounds keep their single-round semantics (a queued HITL
        # answer must not be dropped by the wrap-up).
        return False

    dropped = await drain_follow_ups(session)
    if dropped:
        # Only system events (task-board etc.) may be dropped for the summary
        # round. A queued HITL answer must start its resume round first —
        # dropping it would leave the interrupted tool unanswered forever
        # (same hazard the interrupt branch guards). User direct text also
        # gets its own round; silently discarding it leaves the user without
        # any reply.
        resume_payload = next(
            (item for item in dropped if isinstance(item, InteractiveInput)),
            None,
        )
        if resume_payload is not None:
            residuals = [
                item for item in dropped if item is not resume_payload
            ]
            if residuals and loop_controller is not None:
                for item in residuals:
                    loop_controller.enqueue_follow_up(item)
            nxt = start_round(resume_payload)
            await emit_round("started", nxt.round_id)
            logger.info(
                "[NativeHarness] budget wrap-up deferred: queued HITL answer "
                "starts a resume round first (round_id=%s)",
                nxt.round_id,
            )
            return True
        if any(_is_user_direct_text(item) for item in dropped):
            nxt = start_round(dropped, is_follow_up=True)
            await emit_round("started", nxt.round_id)
            logger.info(
                "[NativeHarness] budget wrap-up deferred: queued user input "
                "starts a follow-up round first (round_id=%s)",
                nxt.round_id,
            )
            return True
        logger.warning(
            "[NativeHarness] budget wrap-up: dropped %d queued system "
            "follow-up(s); the summary round does not replay them",
            len(dropped),
        )
    logger.warning(
        "[NativeHarness] budget wrap-up round granted "
        "(prev_round_id=%s iteration_cap=%s total_exhausted=%s)",
        cmd.round_id,
        getattr(rail, "iteration_cap_hit", False),
        getattr(rail, "total_budget_exhausted", False),
    )
    # Drive the wrap-up round with a dedicated team event instead of
    # replaying the previous round's query (which may be a stale
    # task-board/follow-up batch). The rail consumes the wrap-up slot
    # (stop members / put unfinished tasks back) first so the event body
    # carries the current task-board details.
    payload = None
    prepare = getattr(rail, "prepare_wrap_up_round", None)
    if callable(prepare):
        try:
            # Duck-typed hook: the real rail method is async, but a test
            # double / older rail may expose a sync variant.
            prepared = prepare()
            if inspect.isawaitable(prepared):
                prepared = await prepared
            payload = prepared if isinstance(prepared, dict) else None
        except Exception:  # noqa: BLE001 - fall back to generic event
            logger.warning(
                "[NativeHarness] wrap-up preparation failed",
                exc_info=True,
            )
    from openjiuwen.agent_teams.inbound_render import (
        render_budget_wrap_up_event,
    )

    nxt = start_round(render_budget_wrap_up_event(payload))
    await emit_round("started", nxt.round_id)
    return True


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
        parts = agent_spec.resolve_parts(build_context)
        super().__init__(parts.config.card)

        self._agent_spec = agent_spec
        self._build_context = build_context
        self._extra_rails: list[AgentRail] = list(extra_rails) if extra_rails else []
        self._session: Session | None = None
        self._owns_session: bool = False
        self._slow_round_log_after_seconds: float = parts.config.completion_timeout
        self._st = HarnessInternalState()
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

        # Apply config + tools + spec rails directly onto this instance — no
        # throwaway template DeepAgent.
        apply_deep_agent_parts(self, parts)
        # Transitional team-side rails not yet declared in ``agent_spec.rails``.
        # Mounted after the spec rails so init order matches the legacy path.
        for rail in self._extra_rails:
            self.add_rail(rail)
        # Phase-tracking + boundary-snapshot rail. add_rail routes per event: the
        # model/tool/react-iteration hooks bridge onto the inner ReActAgent,
        # AFTER_TASK_ITERATION stays on this outer DeepAgent.
        self.add_rail(self._snapshot_rail)

    # ------------------------------------------------------------------
    # Read-only accessors
    # ------------------------------------------------------------------

    @property
    def model(self) -> str | None:
        """The harness's model name (from ``deep_config → react_agent config``)."""
        if self._react_agent is not None:
            return self._react_agent.config.model_name
        return None

    @property
    def build_context(self) -> "BuildContext | None":
        """Runtime carrier forwarded to capability providers at build time."""
        return self._build_context

    @property
    def state(self) -> HarnessState:
        """Current lifecycle phase."""
        return self._st.phase

    @property
    def session_id(self) -> str | None:
        """Owned (or injected) session id, or None before ``start()``."""
        return self._session.get_session_id() if self._session is not None else None

    @property
    def last_round_started_ms(self) -> int | None:
        """Wall-ms start of the most recently scheduled outer round.

        Witness boundary for the team layer's all-done renderer:
        a terminal transition not newer than this stamp was already visible to
        the previous round, so re-announcing an empty board would only echo a
        summary the leader has already produced. None until the first round.
        """
        return self._st.last_round_started_ms

    @property
    def paused_at_idle(self) -> bool:
        """pause 落定在 IDLE（无在跑回合、挂起中断待答）的显式标记。

        kernel 的 pending_resume 冷恢复标记据此区分「无回合可续」（跳过
        resume 等用户输入）与「II 起轮的暂停回合」（同样空 query 但应照常
        续跑）。
        """
        return self._st.paused_at_idle

    @property
    def paused_query(self) -> str | None:
        """Originating query of the paused round, when PAUSED.

        The coordination layer persists this so a later cold start can continue
        the round: ``pause -> stop -> start`` becomes ``pause -> resume``.
        """
        return self._st.paused_query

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
        """Run ``ensure_initialized`` (async rail init), then hot-load the
        optional AgentTemplate snapshot carried on the spec.

        Idempotent. ``start`` calls this first; the synchronous config + rail
        mounting already ran in ``__init__``.

        The snapshot mount runs strictly AFTER ``ensure_initialized``: template
        skills bind onto the already-initialized SkillUseRail instead of
        creating a second one. Any failure (invalid snapshot dict, resolve or
        bind error) propagates with ``_prepared`` left False — the member must
        not enter a runnable state half-mounted; there is no retry and no
        fallback to running without the template. Both ``start`` and
        ``run_once`` funnel through here, so the mount always completes before
        the first model call.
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

            self._st.supervisor_task = asyncio.create_task(
                self._supervisor(),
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
        if self._st.supervisor_task is None or self._st.phase is HarnessState.TERMINATED:
            return
        # Cancel in-flight async background tasks before teardown so their
        # completion injection does not race a stopping harness.
        if self._async_tool_runtime is not None:
            self._async_tool_runtime.cancel_all()
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._control.put(_CmdStop(ack=ack))
        try:
            await ack
        except Exception:
            # Supervisor crashed before acking; proceed with teardown anyway.
            logger.debug("[NativeHarness] stop ack rejected", exc_info=True)

        supervisor = self._st.supervisor_task
        if supervisor is not None:
            try:
                await supervisor
            except asyncio.CancelledError:
                pass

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
        logger.info("[NativeHarness] stopped session=%s", self.session_id)

    async def dispose(self) -> None:
        """Permanently destroy this native: stop it, then release its resources.

        Distinct from :meth:`stop`, which is round-end teardown — the native is
        rebuilt next cycle on the same session, so its ``sys_operation`` (id
        stable per session) is deliberately kept alive for reuse. ``dispose`` is
        the destruction hook the permanent-teardown path (coordination stop /
        session discard / member shutdown) calls instead: it drops this agent's
        ``sys_operation`` from the process-global resource manager so a shut-down
        member or discarded session does not leak it. Nothing else removes it
        individually — only ``Runner.stop`` would otherwise clear it at process
        exit.

        The supervisor is stopped first because the permanent-teardown path does
        not always run round-end ``finalize_round`` beforehand (e.g. an external
        ``stop_team`` or a session switch): the native may still be alive with
        its ``ContextEngine`` reading/writing through ``sys_operation``, so
        removing it under a live supervisor would yank a resource still in use.
        ``stop`` is idempotent, so this is a no-op when ``finalize_round`` already
        stopped the native. Idempotent overall and safe to call more than once.
        """
        await self.stop()

        from openjiuwen.core.runner import Runner

        config = self.deep_config
        sys_op = config.sys_operation if config is not None else None
        if sys_op is None:
            return
        # Quiet idempotence: only remove when still present, so a second dispose
        # (or a dispose after Runner.stop already cleared everything) is a no-op.
        if Runner.resource_mgr.get_sys_operation(sys_op.id) is not None:
            Runner.resource_mgr.remove_sys_operation(sys_op.id)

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
        """
        if on_state is not None:
            await self._events.register(_EVENT_STATE, on_state, namespace=_EVENT_NAMESPACE)
        if on_round is not None:
            await self._events.register(_EVENT_ROUND, on_round, namespace=_EVENT_NAMESPACE)

    # ------------------------------------------------------------------
    # External API: send / abort / pause
    # ------------------------------------------------------------------

    async def send(self, content: "str | InteractiveInput | DeferredInput", *, immediate: bool = False) -> str:
        """Push an inbound message to the supervisor.

        ``content`` may be an ``InteractiveInput`` carrying an interrupt resume.
        It still starts a round via ``submit_round``; the task-loop executor
        extracts the InteractiveInput and the inner ReAct agent resumes the
        interrupted turn instead of starting fresh. A resume round settles to
        IDLE on completion rather than continuing the task plan.

        ``content`` may also be a ``DeferredInput`` (rendered at consumption
        time): it stays deferred only when queued as a follow-up; on every
        immediately-consumed path it is rendered up front, and a None render
        starts nothing.

        Behavior by phase:
        - IDLE: starts a new round with ``content``.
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
        self._require_alive()
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        msg = InboxMessage(seq=0, content=content, immediate=immediate)
        await self._control.put(_CmdSend(msg=msg, ack=ack))
        return await ack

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
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._control.put(_CmdPause(ack=ack))
        await ack

    async def resume(self, *, query: str | None = None) -> None:
        """Resume a paused round in place, continuing from its boundary.

        Starts a continuation round over the preserved context: no new user turn
        is appended, so the agent picks up exactly where ``pause()`` stopped it.

        - **warm** (harness is PAUSED): the round is still in memory and its
          cached query is reused; ``query`` is ignored.
        - **cold** (harness is IDLE and ``query`` is given): this harness was
          rebuilt after a stop and its context was restored from the session
          checkpoint. Continue over that context, using the query the pause
          recorded.

        No-op in any other state.
        """
        self._require_alive()
        ack: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._control.put(_CmdResume(ack=ack, query=query))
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
        msg = InboxMessage(seq=0, content=SystemText(query), immediate=False)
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
            self._async_tool_runtime = AsyncToolRuntime(inject=self._inject_async_completion)
        return self._async_tool_runtime

    async def _inject_async_completion(self, text: str) -> None:
        """Feed an async tool's completion text back as a non-immediate send.

        包 SystemText 显式标记：挂起工具中断期间该注入与用户直接文本同形
        （裸 str），准入闸据此推迟而非误当 resume 答复。
        """
        await self.send(SystemText(text), immediate=False)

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

    async def _supervisor(self) -> None:
        """Main supervisor coroutine; sole writer of HarnessInternalState."""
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

    def _has_pending_tool_interrupt(self) -> bool:
        """True while a committed tool interrupt awaits its answer.

        只读正式态 INTERRUPTION_KEY：在途登记（INTERRUPTION_INFLIGHT_KEY）
        覆盖的是 RUNNING 批内窗口，IDLE 时批末 commit 必然
        已发生（异常中止由 invoke finally 清残），无需并查。读态失败不
        阻断开轮——warning 放行，与「不吞异常」纪律一致。
        """
        session = self.loop_session or self._session
        if session is None:
            return False
        try:
            return session.get_state(INTERRUPTION_KEY) is not None
        except Exception as exc:
            logger.warning("[NativeHarness] pending-interrupt probe failed: %s", exc)
            return False

    def _should_defer_during_pending_interrupt(self, content: Any) -> bool:
        """挂起工具中断待答期间的准入判定（_on_send 的 IDLE/PAUSED 分支共用）。

        defer（返回 True）当且仅当：有挂起中断 ∧ 输入非 InteractiveInput
        ∧ 输入非用户直接文本。用户直接文本放行——invoke 层把它当 resume
        答复回填恢复；系统注入（SystemText / DeferredInput /
        GodViewMessage / <team-event> / 非 user 发件的 <team-inbound>）
        推迟到回合收尾 drain。
        """
        if isinstance(content, InteractiveInput):
            return False
        if not self._has_pending_tool_interrupt():
            return False
        return not _is_user_direct_text(content)

    async def _on_send(self, cmd: _CmdSend) -> None:
        """Route a send according to current phase."""
        seq = self._st.next_seq()
        content = cmd.msg.content
        phase = self._st.phase
        # 挂起工具中断（等待用户作答）期间，只有 InteractiveInput 作答有权
        # 开轮：其余输入（看板 nudge/成员消息/godview）若直开新轮，invoke
        # 入口会无条件清 INTERRUPTION_KEY 并把该输入当 resume 答复喂给挂起
        # 工具（react_agent._inner_invoke -> _handle_resume
        # 用户直接文本（str 且非 <team-inbound>/<team-event> 系统
        # 包装）不在此列——它本就该被当 resume 答复（「用 Vue」=回答、
        # 「不用问了按默认做」=带意图的回答），放行开轮即回填恢复。
        if phase in (HarnessState.IDLE, HarnessState.PAUSED) and self._should_defer_during_pending_interrupt(content):
            if self.loop_controller is not None:
                self.loop_controller.enqueue_follow_up(content)
                logger.info(
                    "[NativeHarness] tool interrupt pending; deferred non-answer "
                    "input to follow-up queue (kind=%s)",
                    getattr(content, "kind", type(content).__name__),
                )
            else:
                logger.warning(
                    "[NativeHarness] tool interrupt pending but loop_controller "
                    "is None; dropping non-answer input (kind=%s)",
                    getattr(content, "kind", type(content).__name__),
                )
            self._ack(cmd.ack, seq)
            return
        # A deferred input stays deferred only on its way to the follow-up
        # queue (RUNNING + not immediate) — every immediately-consumed path
        # (round start, steer, paused resume) needs the text now. A render
        # returning None means the state it would describe no longer needs
        # saying: ack and start nothing.
        if isinstance(content, DeferredInput) and not (
                phase is HarnessState.RUNNING and not cmd.msg.immediate
        ):
            try:
                rendered = await content.renderer()
            except Exception as e:
                # 渲染失败只丢本输入——异常逃逸到 supervisor 会把整条成员
                # harness 打进 TERMINATED（改动前同类 DB 异常发生在事件
                # handler 回调里，被回调框架吞掉只丢一轮 nudge）。与
                # resolve_follow_ups 的 drain 路径同口径：warning + 丢弃。
                logger.warning(
                    "[NativeHarness] deferred input render failed on direct path, "
                    "dropping send (kind=%s): %s",
                    content.kind,
                    e,
                )
                self._ack(cmd.ack, seq)
                return
            if rendered is None:
                self._ack(cmd.ack, seq)
                return
            content = rendered
        msg = InboxMessage(seq=seq, content=content, immediate=cmd.msg.immediate)

        if phase is HarnessState.IDLE:
            active = self._start_round(msg.content)
            await self._transition(HarnessState.RUNNING)
            await self._emit_round("started", active.round_id)
        elif phase is HarnessState.RUNNING:
            active = self._st.active
            if msg.immediate and active is not None:
                # Steer the active round via the shared steering queue that the
                # executor drains before the next inner model call.
                self._push_steer(msg.content)
            else:
                # Single next-round source: enqueue a follow-up the round-done
                # decision drains (FIFO across all RUNNING sends).
                self.loop_controller.enqueue_follow_up(msg.content)
        elif phase is HarnessState.PAUSED:
            if isinstance(msg.content, InteractiveInput):
                # An interrupt-resume payload drives its own single round; it
                # cannot be steered into a continuation.
                self._st.paused_query = None
                active = self._start_round(msg.content)
            elif self._st.paused_at_idle:
                # pause 落定在 IDLE（无在跑回合）——无回合可续，用户
                # 文本直接开新轮；invoke 层 _handle_resume 会把它作为挂起
                # 中断的答复消解（续轮+steer 会把空 query 当答复）。读显式
                # 标记而非 paused_query 为空——II 起轮的暂停回合同样空
                # paused_query，但应走下方续轮+steer。
                self._st.paused_query = None
                active = self._start_round(msg.content)
                logger.debug(
                    "[NativeHarness] fresh round from paused-at-IDLE: round_id=%s",
                    active.round_id,
                )
            else:
                # Warm resume + inject: continue the paused round in place and
                # steer the new content into it (the inner loop drains steering
                # before its next model call). This supersedes the legacy
                # "merge onto paused_query and restart the round", which threw
                # away every iteration the paused round had completed.
                query = self._st.paused_query or ""
                self._st.paused_query = None
                active = self._start_round(query, resume_continuation=True)
                self._push_steer(msg.content)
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
        phase = self._st.phase
        if phase is HarnessState.IDLE:
            self._ack(cmd.ack, None)
            return
        if phase is HarnessState.PAUSED:
            self._st.paused_query = None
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
            self._reset_coordinator()
            await self._emit_round_aborted(active.round_id, "abort")
            await self._emit_round("aborted", active.round_id)
            self._st.active = None
            await self._transition(HarnessState.IDLE)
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
            if (
                    phase is HarnessState.IDLE
                    and self._st.active is None
                    and self._has_pending_tool_interrupt()
            ):
                # 挂起工具中断待答的 IDLE——pause 落定 PAUSED，
                # 否则「团队已暂停」回执与内部状态割裂，且 kernel 的
                # pending_resume 冷恢复标记（认 PAUSED）写不下来。
                # paused_query 留空 + paused_at_idle 显式置位：无在跑回合
                # 可续，恢复由用户下一条输入驱动（_on_resume/_on_send 读
                # 本标记，不起空轮——不能用 paused_query 为空代理：
                # InteractiveInput 起轮的回合经正常 pause 后 paused_query
                # 同样为空）。
                self._st.paused_query = ""
                self._st.paused_at_idle = True
                await self._transition(HarnessState.PAUSED)
                logger.info(
                    "[NativeHarness] pause settled at IDLE with pending "
                    "tool interrupt"
                )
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
        self._st.paused_at_idle = False

        # Arm the cooperative stop first — it is the correctness authority; the
        # hard-cancel below is only a promptness optimisation.
        active.pause_requested = True

        if active.model_call_in_flight:
            await self._hard_cancel_round(active)
            await self._rollback_to_snapshot(
                active.last_iter_snapshot or active.pre_round_snapshot,
            )
            self._reset_coordinator()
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
        phase = self._st.phase
        if phase is HarnessState.PAUSED:
            if self._st.paused_at_idle:
                # pause 落定在 IDLE（无在跑回合）——续轮会把空串当挂起中断
                # 的答复喂给工具（_handle_resume）。留在 PAUSED 等用户输入
                # （_on_send 的 PAUSED 分支）。
                logger.info(
                    "[NativeHarness] resume skipped: paused at IDLE, "
                    "awaiting user input"
                )
                self._ack(cmd.ack, None)
                return
            query = self._st.paused_query or ""
        elif phase is HarnessState.IDLE and cmd.query is not None:
            query = cmd.query
        else:
            # Only a paused (warm) or checkpoint-restored (cold) harness resumes.
            self._ack(cmd.ack, None)
            return

        self._st.paused_query = None
        active = self._start_round(query, resume_continuation=True)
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
        if was_graceful:
            await self._drain_follow_ups_discard(session)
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
                nxt = self._start_round(active.original_query, failure_retry=True)
                await self._emit_round("started", nxt.round_id)
                return
            logger.warning(
                "[NativeHarness] round_id=%s died abnormally (%s)%s; "
                "giving up on its query and going idle",
                cmd.round_id,
                death_reason,
                " again after a retry" if active.failure_retry else "",
            )
            await self._transition(HarnessState.IDLE)
            return

        result_type = (cmd.result or {}).get("result_type")
        if result_type == "interrupt":
            # 中断收尾前必须排空 follow-up 队列：中断等待期（工具批尚未走完、
            # commit 未发生）按 RUNNING 语义入队的输入——修复后窗口内
            # 早到的 InteractiveInput 作答即走此路——若随旧逻辑直接 IDLE 将
            # 滞留队列永久悬挂（中断已 commit，但没有任何路径再消费该队列）。
            # 含 InteractiveInput 时以它直接开 resume 轮：此时 INTERRUPTION_KEY
            # 已在批末 commit，新轮 invoke 读取正式态走 handle_resume，与
            # 「IDLE 后晚到作答经 send 直开新轮」的正常路径同效。队列中的其余
            # 输入（如看板 DeferredInput）重新入队，resume 轮收尾时按既有
            # drain 顺序消费（resume 轮 settle 先 drain 再判 is_resume 落 IDLE）。
            follow_ups = await self._drain_pending_follow_ups(session)
            resume_payload: Any = None
            if follow_ups:
                residuals: list = []
                for item in follow_ups:
                    if resume_payload is None and isinstance(item, InteractiveInput):
                        resume_payload = item
                    else:
                        residuals.append(item)
                if residuals and self.loop_controller is not None:
                    for item in residuals:
                        self.loop_controller.enqueue_follow_up(item)
            if resume_payload is not None:
                nxt = self._start_round(resume_payload)
                await self._emit_round("started", nxt.round_id)
                return
            await self._transition(HarnessState.IDLE)
            return
        if coordinator.is_aborted:
            await self._transition(HarnessState.IDLE)
            return

        # Stop-condition evaluators (iteration budget / total budget /
        # timeout / completion promise). The supervisor bypasses
        # DeepAgent._run_task_loop, so this is the only evaluation point for
        # the team runtime. A budget stop wins over queued follow-ups —
        # the round is over.
        # A text-only round never fires AFTER_REACT_ITERATION, so the rail's
        # tick-based exhaustion flag may be stale at settle time; refresh it
        # with the non-mutating ledger probe before evaluating.
        rail = getattr(self, "_task_completion_rail", None)
        refresh_budget = getattr(rail, "refresh_budget_state", None)
        if refresh_budget is not None:

            try:
                refresh_budget()
            except Exception:  # noqa: BLE001 - probe must never break a settle
                logger.warning(
                    "[NativeHarness] budget state refresh failed",
                    exc_info=True,
                )
        try:
            should_continue = coordinator.should_continue()
        except Exception:  # noqa: BLE001 - evaluation must never break a round
            logger.warning(
                "[NativeHarness] stop-condition evaluation failed",
                exc_info=True,
            )
            should_continue = True
        if not should_continue:
            logger.warning(
                "[NativeHarness] task loop stopped by %s (round_id=%s)",
                coordinator.stop_reason,
                cmd.round_id,
            )
            # 成员侧 total 耗尽收口：本成员已停轮，立即把自己的在途任务
            # 回池，不再等 leader 收尾轮。回调仅成员接线，
            # leader 侧为 None。fail-open：回池失败不阻断停轮。
            repool = getattr(rail, "on_total_budget_exhausted", None)
            if repool is not None and getattr(
                    rail, "total_budget_exhausted", False,
            ):
                try:
                    await repool()
                except Exception:  # noqa: BLE001 - 回池失败只告警
                    logger.warning(
                        "[NativeHarness] total-budget repool callback failed",
                        exc_info=True,
                    )
            await self._transition(HarnessState.IDLE)
            return

        # Budget wrap-up: grant the dedicated summary round BEFORE the
        # follow-up drain.
        if await _grant_budget_wrap_up_round(
                active=active,
                cmd=cmd,
                rail=rail,
                session=session,
                drain_follow_ups=self._drain_pending_follow_ups,
                start_round=self._start_round,
                emit_round=self._emit_round,
                loop_controller=getattr(self, "loop_controller", None),
        ):
            return

        # Decision priority (matches _run_task_loop):
        #   follow-up (external immediate=False sends) > remaining task-plan task.
        follow_ups = await self._drain_pending_follow_ups(session)
        if follow_ups is not None:
            nxt = self._start_round(follow_ups, is_follow_up=True)
            await self._emit_round("started", nxt.round_id)
            return

        # A resume round has single-round semantics: it must not continue the
        # task plan using its InteractiveInput query (that would re-resume an
        # already-cleared interrupt). Settle to IDLE; any follow-up queued above
        # still ran first.
        if is_resume:
            await self._transition(HarnessState.IDLE)
            return

        # A continuation round that resumed a paused InteractiveInput round has
        # no replayable query, so there is nothing to drive a task-plan
        # continuation with.
        if self._has_remaining_tasks(session) and active.original_query:
            nxt = self._start_round(active.original_query)
            await self._emit_round("started", nxt.round_id)
            return

        await self._transition(HarnessState.IDLE)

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
            is_follow_up: bool = False,
            failure_retry: bool = False,
            resume_continuation: bool = False,
    ) -> ActiveRound:
        """Create an ActiveRound (with a pre-round baseline snapshot) and schedule it.

        ``PhaseSnapshotRail`` locates this round through the harness back-ref
        (``harness._st.active``), which is valid from the TaskScheduler exec task
        where the inner loop runs — unlike a ContextVar set here.

        Args:
            query: Query to drive this round. A list is a batch of follow-ups
                drained together, handed over unjoined so the inner agent's
                ON_USER_MESSAGE rails see the individual inputs.
            is_follow_up: Whether this round continues a prior one (passed to
                ``submit_round`` so the executor treats it as a follow-up).
            failure_retry: Whether this round is the one-shot retry of a round
                that died abnormally (see ``_on_round_done``).
            resume_continuation: Whether this round resumes a paused round from
                its preserved context. The inner loop then appends no user turn;
                ``query`` is only kept as ``original_query`` so a task-plan
                continuation can still reuse it.
        """
        round_id = self._st.next_round_id()
        # 记录本轮起跑时刻（wall ms，与任务 updated_at 同源），
        # 供 all-done 渲染的时间戳见证抑制。渲染发生在 drain/_on_send 的
        # 本轮起跑之前，读到的一定是「上一轮」的戳，语义天然正确。
        self._st.last_round_started_ms = int(time.time() * 1000)
        # 任何新轮起跑即脱离 paused-at-IDLE 态（标记只在无在跑回合
        # 的 PAUSED 窗口内有意义）。
        self._st.paused_at_idle = False
        task_id = uuid.uuid4().hex
        pre_round = capture_snapshot(self, self._session, index=0)

        active = ActiveRound(
            round_id=round_id,
            task_id=task_id,
            original_query=query,
            deep_agent=self,
            task=None,  # type: ignore[arg-type]  # assigned right after create_task
            steering_queue=asyncio.Queue(),
            failure_retry=failure_retry,
            pre_round_snapshot=pre_round,
        )

        async def _runner() -> None:
            await self._run_round(active, is_follow_up, resume_continuation)

        task = asyncio.create_task(_runner(), name=f"native_harness_round[{round_id}]")
        active.task = task
        self._st.active = active
        logger.info(
            "[NativeHarness] round_id=%s started query=%s follow_up=%s",
            round_id,
            pii_preview(query),
            is_follow_up,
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
        slow_log_task = asyncio.create_task(
            self._log_slow_round_until_done(active),
            name=f"native_harness_slow_round_log[{active.round_id}]",
        )
        # Per-round BEFORE/AFTER_INVOKE lifecycle. The supervisor drives outer
        # rounds directly (bypassing DeepAgent.invoke), so the invoke-level
        # callbacks have no other firing site here — each outer round is one
        # logical invoke. The task-iteration callbacks still fire independently
        # inside the shared TaskLoopEventExecutor; this wraps a separate ctx.
        inv_inputs = InvokeInputs(
            query=active.original_query,
            conversation_id=self._session.get_session_id(),
        )
        ctx = AgentCallbackContext(agent=self, inputs=inv_inputs, session=self._session)
        try:
            async with ctx.lifecycle(
                    AgentCallbackEvent.BEFORE_INVOKE,
                    AgentCallbackEvent.AFTER_INVOKE,
            ):
                await self.loop_controller.submit_round(
                    self._session,
                    active.original_query,
                    is_follow_up=is_follow_up,
                    task_id=active.task_id,
                    resume_continuation=resume_continuation,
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
                if not self._is_control_result(result):
                    # Budget marking at the round boundary: the supervisor
                    # never runs DeepAgent._run_task_loop, so the stop-reason
                    # tag must be applied here, BEFORE the result is written.
                    result = self._tag_budget_result_at_boundary(result)
                    rail = getattr(self, "_task_completion_rail", None)
                    if rail is not None and rail.should_suppress_budget_result(result):
                        # Pre-wrap-up control payload: the granted wrap-up
                        # round is the user-visible answer, not this canned
                        # budget-stopped round.
                        logger.info(
                            "[NativeHarness] round_id=%s budget-stop control "
                            "payload withheld (wrap-up round follows)",
                            active.round_id,
                        )
                    else:
                        await self._write_round_result_to_stream(result, self._session)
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
            await self._cancel_slow_log_task(slow_log_task)
            await self._control.put(
                _CmdRoundFinished(
                    round_id=active.round_id,
                    error=error,
                    result=result,
                ),
            )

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

    def _tag_budget_result_at_boundary(self, result: Any) -> Any:
        """Apply the budget tag when this round is the loop's last.

        Mirrors ``DeepAgent._run_task_loop``'s publish-then-tag sequence:
        the supervisor evaluates the same ``LoopCoordinator`` evaluator
        chain at the round boundary, so a budget stop reason is available
        before the round result is written to the stream.
        """
        # Member-exhausted wrap-up round: the rail is armed by the kernel
        # when every non-leader member exhausted with unassigned PENDING
        # tasks. Tag the round result so the consumer closes it without
        # waiting for the 600s kill fallback.
        rail = getattr(self, "_task_completion_rail", None)
        consume = getattr(rail, "consume_member_exhausted_endgame", None)
        if callable(consume):
            try:
                endgame = consume() is True
            except Exception:  # noqa: BLE001 - tagging must not break a round
                endgame = False
            if endgame:
                tagged = dict(result) if isinstance(result, dict) else result
                if isinstance(tagged, dict):
                    tagged["stop_reason"] = "member_exhausted"
                logger.warning(
                    "[NativeHarness] member-exhausted wrap-up round ended: "
                    "stop_reason=member_exhausted",
                )
                return tagged
        coordinator = self.loop_coordinator
        if coordinator is None:
            return result
        try:
            should_continue = coordinator.should_continue()
        except Exception:  # noqa: BLE001 - evaluation must never break a round
            logger.warning(
                "[NativeHarness] stop-condition evaluation failed",
                exc_info=True,
            )
            return result
        if should_continue:
            return result
        tagged = self._tag_budget_stop_result(result, coordinator.stop_reason)
        if tagged is not result:
            logger.warning(
                "[NativeHarness] task loop exhausted: stop_reason=%s "
                "rounds=%d",
                coordinator.stop_reason,
                coordinator.current_iteration,
            )
        return tagged

    def refresh_loop_evaluators(self) -> None:
        """Rebuild the coordinator's evaluator chain from the rail.

        The team layer wires ``budget_tick`` / wrap-up hooks AFTER the
        harness (and its coordinator) are built, so the chain must be
        refreshed once the wiring lands.
        """
        coordinator = self.loop_coordinator
        rail = getattr(self, "_task_completion_rail", None)
        if coordinator is None or rail is None:
            return
        coordinator.set_evaluators(rail.build_evaluators())

    async def _log_slow_round_until_done(self, active: ActiveRound) -> None:
        """Log non-terminal slow-round warnings until the round task finishes."""
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        await asyncio.sleep(self._slow_round_log_after_seconds)
        while True:
            elapsed = loop.time() - started_at
            logger.warning(
                "[NativeHarness] slow round: round_id=%s task_id=%s session_id=%s elapsed=%.3fs state=%s query=%s",
                active.round_id,
                active.task_id,
                self.session_id,
                elapsed,
                self.state.value,
                pii_preview(active.original_query),
            )
            await asyncio.sleep(_SLOW_ROUND_REPEAT_LOG_INTERVAL_SECONDS)

    async def _cancel_slow_log_task(self, task: asyncio.Task) -> None:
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
        ``active.task_id`` (``submit_round`` returns before it completes). So we
        MUST cancel that scheduler task first (which fires ``executor.cancel`` →
        ``coordinator.request_abort`` + cancels the exec task → ``invoke``'s
        CancelledError handler clears the current round). Only then cancel the
        supervisor's ``_run_round`` task that is blocked on
        ``wait_round_completion``.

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

    async def _cancel_round_task(self, active: ActiveRound) -> None:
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

    def _push_steer(self, content: str) -> None:
        """Push a steering message into the shared steering queue."""
        handler = self.event_handler
        if handler is not None and handler.interaction_queues is not None:
            handler.interaction_queues.push_steer(content)

    async def _drain_pending_follow_ups(self, session: Session) -> list[str] | None:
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
        new_follow_ups = await controller.drain_follow_up() if controller is not None else []
        st = self.load_state(session)
        if new_follow_ups:
            st.pending_follow_ups.extend(new_follow_ups)
        if not st.pending_follow_ups:
            return None
        batch = list(st.pending_follow_ups)
        st.pending_follow_ups.clear()
        self.save_state(session, st)
        return batch

    async def _drain_follow_ups_discard(self, session: Session) -> None:
        """Drop all queued follow-ups (LoopQueues + state) on graceful stop.

        Deferred inputs are discarded unresolved — nothing renders on a
        stop path.
        """
        controller = self.loop_controller
        if controller is not None:
            await controller.drain_follow_up()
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
        await self._events.trigger(
            _EVENT_STATE,
            old=old_phase,
            new=new_phase,
            session_id=self.session_id,
        )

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
