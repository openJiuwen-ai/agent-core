# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Stream + status adaptation for TeamAgent over a MemberRuntime.

The runtime (NativeHarness supervisor, or an external CLI runtime) owns round
driving and input delivery. This controller only:

- forwards ``runtime.outputs()`` chunks — tagged as ``TeamOutputSchema`` — into
  the member's ``stream_queue`` and to fan-out observers;
- maps the runtime's phase/round events onto MemberStatus / ExecutionStatus;
- forwards cancel/abort to the runtime.

It no longer drives rounds, queues pending inputs, or re-starts itself: the
single-supervisor model in the runtime makes those obsolete.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
import uuid
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Optional,
)

from openjiuwen.agent_teams.harness.state import HarnessState
from openjiuwen.agent_teams.models.pool import INTELLI_ROUTER_UNIFIED_MODEL
from openjiuwen.agent_teams.schema.status import (
    ExecutionStatus,
    MemberStatus,
)
from openjiuwen.agent_teams.schema.stream import TeamOutputSchema
from openjiuwen.core.common.logging import set_member_id, team_logger
from openjiuwen.core.foundation.llm.utils.provider_error import is_provider_billing_error
from openjiuwen.core.session.stream.base import OutputSchema

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.blueprint import TeamAgentBlueprint
    from openjiuwen.agent_teams.agent.resources import PrivateAgentResources
    from openjiuwen.agent_teams.agent.state import TeamAgentState

# Async callback fired for each chunk produced by this controller, after the
# chunk has been tagged with the producing member name. Used by SpawnManager to
# forward in-process teammate chunks into the leader's stream_queue.
ChunkObserver = Callable[[OutputSchema], Awaitable[None]]

# Transient DeepAgent round errors surface as a ``task_failed`` chunk carrying a
# ``[code] ...`` prefix; code 181001 is retryable unless a direct provider
# rejected the request for billing. The forwarder detects retryable failures,
# swallows the failed round's remaining chunks, and re-drives the round with a
# retry query. Exhausted / non-retryable failures are forwarded so the consumer
# sees the error (the supervisor model removed the old raise-based exhaustion).
_MAX_RETRY_ATTEMPTS = 10
_RETRYABLE_ERROR_CODES = {181001}
# How long the team must *stay* at rest before the idle marker is emitted.
# Member statuses cross the quiescent set constantly in the seams between
# rounds — a teammate settling to READY a beat before the leader picks its
# next move looks exactly like a finished team for a few milliseconds. The
# marker is only meaningful if the quiet holds, so it is debounced.
_TEAM_IDLE_DEBOUNCE_SECONDS = 2.0
_RETRY_QUERY = "刚才有异常状况，继续执行"
_TASK_FAILED_PAYLOAD_TYPE = "task_failed"
_ERROR_CODE_PATTERN = re.compile(r"^\[(\d+)\]")
# Stream chunks a model-group member's forwarder reads to name the model that
# actually ran (see StreamController._name_model_group_model).
_LLM_ROUTE_CHUNK_TYPE = "llm_route"
_CONTEXT_USAGE_CHUNK_TYPE = "context.usage"


def _rename_logical_model(value: Any, name: str) -> Any:
    """Copy ``value`` with every ``"model": "*"`` entry renamed to ``name``.

    A usage snapshot repeats the model at the top level and inside nested
    aggregation keys (``kv_cache.session.aggregation_key``); all of them are
    renamed so no ``"*"`` reaches a reader.
    """
    if isinstance(value, dict):
        return {
            key: name if key == "model" and item == INTELLI_ROUTER_UNIFIED_MODEL else _rename_logical_model(item, name)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_rename_logical_model(item, name) for item in value]
    return value


def _detect_task_failed(chunk: Any) -> "tuple[int | None, str] | None":
    """Return ``(code, text)`` when ``chunk`` is a task_failed frame, else None."""
    payload = getattr(chunk, "payload", None)
    if payload is None:
        return None
    if getattr(payload, "type", None) != _TASK_FAILED_PAYLOAD_TYPE:
        return None
    text = ""
    data = getattr(payload, "data", None) or []
    if data:
        text = getattr(data[0], "text", "") or ""
    code: Optional[int] = None
    match = _ERROR_CODE_PATTERN.match(text)
    if match:
        try:
            code = int(match.group(1))
        except ValueError:
            code = None
    return code, text


class StreamController:
    """Adapts a MemberRuntime's output stream + lifecycle events to the team.

    Responsibilities:
    - Forward + tag the runtime's output chunks; fan out to observers.
    - Map runtime phase/round events onto MemberStatus / ExecutionStatus.
    - Forward cancel/abort to the runtime.
    """

    def __init__(
        self,
        *,
        blueprint_getter: Callable[[], Optional["TeamAgentBlueprint"]],
        state: "TeamAgentState",
        resources: "PrivateAgentResources",
        status_updater: Callable[[MemberStatus], Any],
        execution_updater: Callable[[ExecutionStatus], Any],
        wake_mailbox_callback: Optional[Callable[[], Any]] = None,
        request_completion_poll_callback: Optional[Callable[[], Awaitable[None]]] = None,
        member_startup_reconciler: Optional[Callable[[], Awaitable[None]]] = None,
        task_board_probe: Optional[Callable[[], Awaitable[bool]]] = None,
        model_group_label_getter: Optional[Callable[[], Optional[str]]] = None,
        served_model_recorder: Optional[Callable[[str], Awaitable[bool]]] = None,
        team_quiet_callback: Optional[Callable[[], None]] = None,
        failure_report_sink: Optional[Callable[[int, str], Awaitable[None]]] = None,
    ):
        self._get_blueprint = blueprint_getter
        # Fatal round-failure reporting sink: hands one round-crash death
        # (round id + error text) to the host wiring, which forwards it to the
        # leader mailbox. None disables reporting (tests, leader-less wiring);
        # delivery is best-effort and never breaks the stream.
        self._failure_report_sink = failure_report_sink
        # Fired once the roster has held still for the debounce window,
        # whatever the task board says: goal mode uses it to give the
        # leader's open goal a turn. None when goal mode is off.
        self._team_quiet_callback = team_quiet_callback
        self._state = state
        self._resources = resources
        self._update_status = status_updater
        self._update_execution = execution_updater
        self._wake_mailbox_callback = wake_mailbox_callback
        # Fired at round-chain end (runtime back to IDLE) with no pending work.
        # The leader wires it to enqueue a POLL_TASK so team completion is
        # re-evaluated immediately; teammates pass None.
        self._request_completion_poll = request_completion_poll_callback
        # Also fired at round-chain end, just before the completion poll: the
        # leader checks whether the board holds work nobody was ever started
        # for. Its own round having just ended is the sharpest moment to ask —
        # whatever this round meant to set up is now fully expressed. Teammates
        # pass None; they own no roster.
        self._reconcile_member_startup = member_startup_reconciler
        # Second condition of the team-idle marker: "is the task board at
        # rest?". Asked once, only after the roster has held still for the
        # whole debounce window — a member view alone cannot tell a finished
        # team from one whose members all happen to be between rounds with
        # work still on the board. None means "unknown", which is what every
        # non-leader passes; it never schedules a marker anyway.
        self._task_board_probe = task_board_probe
        # Model-group naming. A model-group pool runs every member on the
        # logical "*" model and the router picks the real one per call, so the
        # forwarder reads the route events off the stream to name what ran:
        # the label getter returns the group's name (None outside a model
        # group, which turns all of this off), the recorder persists a changed
        # routed model so the leader's roster can show it.
        self._model_group_label_getter = model_group_label_getter
        self._served_model_recorder = served_model_recorder
        # Route selected since the last post-call usage snapshot, i.e. the
        # route of the model call that snapshot reports on.
        self._pending_route: Optional[dict[str, Any]] = None
        # Routed model last persisted by the recorder.
        self._recorded_model: Optional[str] = None

        self.stream_queue: Optional[asyncio.Queue] = None
        # Observers fan-out chunks to external consumers (e.g. leader's
        # stream_queue receiving a teammate's chunks). Empty by default;
        # SpawnManager wires entries when a teammate is spawned in-process.
        self._chunk_observers: list[ChunkObserver] = []
        # Background task pumping runtime.outputs() into the stream; per cycle.
        self._forward_task: Optional[asyncio.Task] = None
        # In-flight served-model writes, kept so failures are observed.
        self._served_model_tasks: set[asyncio.Task] = set()
        # Pending debounced team-idle marker (leader only). At most one is
        # ever alive: arming replaces, any movement cancels, and both stream
        # teardown paths cancel. See _schedule / _cancel below.
        self._idle_marker_task: Optional[asyncio.Task] = None
        # Stream-scoped monotonic activity epoch (leader stream): incremented
        # before admitting a follow-up/interrupt resume so stale team.idle
        # frames already queued or mid-debounce can be distinguished from new
        # work without blocking the stream consumer.
        self._stream_id: str = uuid.uuid4().hex
        self._activity_epoch: int = 0
        # Transient-retry state (per cycle): attempts so far, and whether to
        # swallow the remaining chunks of a round that emitted a retryable
        # task_failed (reset when the next round starts).
        self._retry_attempt: int = 0
        self._swallow_failed_round: bool = False

    def _member_name(self) -> Optional[str]:
        bp = self._get_blueprint()
        return bp.member_name if bp else None

    @property
    def stream_id(self) -> str:
        """Return the identifier of the current stream cycle."""
        return self._stream_id

    @property
    def activity_epoch(self) -> int:
        """Return the current monotonic activity epoch of this stream cycle."""
        return self._activity_epoch

    @property
    def has_pending_team_idle(self) -> bool:
        """Return whether a debounced team-idle timer is currently armed."""
        task = self._idle_marker_task
        return task is not None and not task.done()

    def advance_activity_epoch(self) -> tuple[str, int]:
        """Advance the stream activity epoch and cancel any pending idle timer.

        Called before admitting new team work so any ``team.idle`` emitted by
        that work carries at least the returned epoch, while any older
        ``team.idle`` still in flight or already queued carries a smaller one.
        """
        self._activity_epoch += 1
        self.cancel_team_idle()
        return self._stream_id, self._activity_epoch

    def reschedule_team_idle_if_idle(self) -> None:
        """Re-arm the debounced team-idle marker if the roster is still at rest.

        Used when a pre-admitted interaction cancelled an already-armed idle
        timer and the roster remains idle afterwards (for example on failure,
        exception, or a payload that produces no member status transition such
        as messaging a passive human member).
        """
        if self.stream_queue is None or self.has_pending_team_idle:
            return
        registry = self._state.member_registry
        if registry is not None and registry.is_idle():
            self.schedule_team_idle()

    # ------------------------------------------------------------------
    # Observers + chunk tagging
    # ------------------------------------------------------------------

    def add_chunk_observer(self, cb: ChunkObserver) -> None:
        """Register a chunk observer fired after each chunk is tagged.

        Observers run after the producing member name has been stamped onto the
        chunk and after the chunk has been put into this controller's own
        ``stream_queue``. An observer raising an exception is automatically
        detached so it cannot stall the producer's main stream.
        """
        self._chunk_observers.append(cb)

    def remove_chunk_observer(self, cb: ChunkObserver) -> None:
        """Detach a previously-registered observer; idempotent."""
        with contextlib.suppress(ValueError):
            self._chunk_observers.remove(cb)

    def _tag_chunk(self, chunk: Any) -> Any:
        """Stamp the producing member name and role onto the chunk.

        Plain ``OutputSchema`` instances are upgraded to ``TeamOutputSchema``;
        already-tagged chunks whose ``source_member`` and ``role`` match are
        returned untouched. Non-OutputSchema chunks pass through unchanged.
        """
        bp = self._get_blueprint()
        member_name = bp.member_name if bp else None
        role = bp.role if bp else None
        if not member_name or not isinstance(chunk, OutputSchema):
            return chunk
        if isinstance(chunk, TeamOutputSchema):
            if chunk.source_member == member_name and chunk.role == role:
                return chunk
            return chunk.model_copy(update={"source_member": member_name, "role": role})
        return TeamOutputSchema.from_output(chunk, source_member=member_name, role=role)

    async def _name_model_group_model(self, chunk: Any) -> Any:
        """Replace the logical ``"*"`` model with the model a model group ran.

        Only active on a model-group pool. A selected ``llm_route`` event is
        remembered (and persisted when the routed model changed); the next
        post-call ``context.usage`` snapshot -- the one for that same call --
        names its model and route. Any other ``"*"`` snapshot (no route was
        selected, or no model call behind it) names the model group instead.
        Every other chunk passes through untouched.
        """
        chunk_type = getattr(chunk, "type", None)
        if chunk_type not in (_LLM_ROUTE_CHUNK_TYPE, _CONTEXT_USAGE_CHUNK_TYPE):
            return chunk
        payload = getattr(chunk, "payload", None)
        if not isinstance(payload, dict) or self._model_group_label_getter is None:
            return chunk
        label = self._model_group_label_getter()
        if label is None:
            return chunk
        if chunk_type == _LLM_ROUTE_CHUNK_TYPE:
            if payload.get("status") == "selected" and payload.get("model_name"):
                self._pending_route = payload
                # The roster names models the way the group offers them (the
                # same name the routed prompt received), not by provider name.
                # The member-row write rides a background task: the stream the
                # user is reading never waits for it.
                self._record_served_model_soon(str(payload.get("routed_model") or payload["model_name"]))
            return chunk
        if payload.get("model") != INTELLI_ROUTER_UNIFIED_MODEL:
            return chunk
        route = None
        if payload.get("phase") == "post_call":
            route, self._pending_route = self._pending_route, None
        # Name the model the way the group offers it (the name the routed
        # prompt itself received); the provider-facing name is the fallback.
        name = str(route.get("routed_model") or route["model_name"]) if route else label
        named = _rename_logical_model(payload, name)
        if route and route.get("route_id") and not named.get("deployment"):
            named["deployment"] = str(route["route_id"])
        return chunk.model_copy(update={"payload": named})

    def _record_served_model_soon(self, model_name: str) -> None:
        """Record the served model off the stream.

        The write targets the member row in the team DB; it must never hold
        up the chunk flow the user is reading. The task reference is kept so
        a failure is observed rather than collected mid-flight.
        """
        task = asyncio.create_task(self._record_served_model(model_name))
        self._served_model_tasks.add(task)
        task.add_done_callback(self._served_model_tasks.discard)

    async def _record_served_model(self, model_name: str) -> None:
        """Persist ``model_name`` as this member's routed model when it changed."""
        if self._served_model_recorder is None or model_name == self._recorded_model:
            return
        try:
            recorded = await self._served_model_recorder(model_name)
        except Exception:
            team_logger.warning(
                "[{}] failed to record routed model {}", self._member_name() or "?", model_name, exc_info=True
            )
            return
        # A write that found no member row (the leader before build_team) is
        # retried on the next route instead of being treated as done.
        if recorded:
            self._recorded_model = model_name

    # ------------------------------------------------------------------
    # Lifecycle: attach to / detach from the runtime for one run cycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Attach the output forwarder + status/round mappers to the runtime.

        Called once per run cycle (by coordination, after the runtime started).
        Idempotent on the forwarder task.
        """
        harness = self._resources.harness
        if harness is None:
            return
        self._retry_attempt = 0
        self._swallow_failed_round = False
        self._stream_id = uuid.uuid4().hex
        self._activity_epoch = 0
        await harness.subscribe(on_state=self._map_state, on_round=self._map_round)
        if self._forward_task is None or self._forward_task.done():
            self._forward_task = asyncio.create_task(self._forward_outputs())

    async def stop(self) -> None:
        """Stop the output forwarder. The runtime unregisters its own events."""
        self.cancel_team_idle()
        task = self._forward_task
        self._forward_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        # Let in-flight served-model writes finish: they are quick and the
        # record is cheaper to complete than to re-derive on the next route.
        for write_task in list(self._served_model_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await write_task
        self._served_model_tasks.clear()

    async def _forward_outputs(self) -> None:
        """Pump runtime.outputs() into the stream queue + observers for the cycle."""
        harness = self._resources.harness
        if harness is None:
            return
        member_name = self._member_name()
        if member_name:
            set_member_id(member_name)
        try:
            async for chunk in harness.outputs():
                if await self._handle_retry(chunk):
                    continue
                if self._swallow_failed_round:
                    continue
                chunk = await self._name_model_group_model(chunk)
                tagged = self._tag_chunk(chunk)
                if self.stream_queue is not None:
                    await self.stream_queue.put(tagged)
                # Fan out to observers; an observer raising must NOT block our
                # own stream — auto-detach so a misbehaving consumer cannot stall
                # the producer.
                for ob in list(self._chunk_observers):
                    try:
                        await ob(tagged)
                    except Exception:
                        team_logger.exception(
                            "[{}] chunk observer raised; detaching",
                            member_name or "?",
                        )
                        self.remove_chunk_observer(ob)
        # CancelledError is BaseException, never caught by ``except Exception`` —
        # cancellation propagates without an explicit re-raise clause.
        except Exception:
            team_logger.exception("[{}] output forwarder crashed", member_name or "?")

    async def _emit_retry_output(self, code: int | None, text: str) -> None:
        """Expose a retryable failure as visible streamed model output."""
        retry_chunk = self._tag_chunk(
            OutputSchema(
                type="llm_output",
                index=0,
                payload={
                    "content": (
                        f"\n\n[Retry {self._retry_attempt}/{_MAX_RETRY_ATTEMPTS}] "
                        f"{text}\n\n"
                    ),
                    "retrying": True,
                    "attempt": self._retry_attempt,
                    "max_attempts": _MAX_RETRY_ATTEMPTS,
                    "error_code": code,
                },
            )
        )
        if self.stream_queue is not None:
            await self.stream_queue.put(retry_chunk)
        for observer in list(self._chunk_observers):
            try:
                await observer(retry_chunk)
            except Exception:
                team_logger.exception(
                    "[{}] retry observer raised; detaching",
                    self._member_name() or "?",
                )
                self.remove_chunk_observer(observer)

    async def _handle_retry(self, chunk: Any) -> bool:
        """Detect a task_failed chunk and drive transient retry.

        Returns True when retry handling consumed the chunk (caller skips it). A
        retryable failure within the attempt budget swallows the rest of the
        failed round and re-drives it with a retry query (a follow-up round); an
        exhausted / non-retryable failure falls through (returns False) so the
        task_failed chunk reaches the consumer.
        """
        detected = _detect_task_failed(chunk)
        if detected is None:
            return False
        code, text = detected
        harness = self._resources.harness
        if harness is not None and code in _RETRYABLE_ERROR_CODES and self._retry_attempt < _MAX_RETRY_ATTEMPTS:
            # Router errors may mention a failed deployment's balance while a
            # different deployment is still usable. Keep the router's behavior.
            if is_provider_billing_error(text) and not (
                self._model_group_label_getter and self._model_group_label_getter()
            ):
                return False
            self._retry_attempt += 1
            team_logger.warning(
                "DeepAgent round transient error (code=%s, attempt=%d/%d): %s",
                code,
                self._retry_attempt,
                _MAX_RETRY_ATTEMPTS,
                text,
            )
            self._swallow_failed_round = True
            await self._emit_retry_output(code, text)
            await harness.send(_RETRY_QUERY)
            return True
        team_logger.error(
            "DeepAgent round failed (code=%s, attempts=%d): %s",
            code,
            self._retry_attempt,
            text,
        )
        return False

    # ------------------------------------------------------------------
    # Status / execution mapping (driven by runtime events)
    # ------------------------------------------------------------------

    async def _map_state(self, new: HarnessState) -> None:
        """Map a runtime phase transition onto MemberStatus.

        ``RUNNING`` → BUSY, ``IDLE`` → READY (and round-chain-end settling).
        ``PAUSING`` / ``PAUSED`` / ``TERMINATED`` leave member status to the
        lifecycle layer.

        This edge is also where ``TeamAgentState.idle_since`` — the member's
        process-local idle clock feeding the stale-task sweep — is started
        and cleared. Pause-adjacent phases stay untouched here; the resume
        path re-bases the clock via ``TeamAgent.refresh_idle_baseline()``.
        """
        if new is HarnessState.RUNNING:
            self._state.idle_since = None
            await self._update_status(MemberStatus.BUSY)
        elif new is HarnessState.IDLE:
            self._state.idle_since = time.monotonic()
            await self._update_status(MemberStatus.READY)
            await self._on_idle_settled()

    async def _map_round(self, kind: str, round_id: int = 0, result: Optional[dict] = None) -> None:
        """Map a runtime round event onto ExecutionStatus, walking legal edges."""
        if kind == "started":
            self._swallow_failed_round = False
            await self._update_execution(ExecutionStatus.STARTING)
            await self._update_execution(ExecutionStatus.RUNNING)
        elif kind == "finished":
            await self._update_execution(ExecutionStatus.COMPLETING)
            await self._update_execution(ExecutionStatus.COMPLETED)
            await self._update_execution(ExecutionStatus.IDLE)
        elif kind in ("aborted", "paused"):
            await self._update_execution(ExecutionStatus.CANCEL_REQUESTED)
            await self._update_execution(ExecutionStatus.CANCELLING)
            await self._update_execution(ExecutionStatus.CANCELLED)
            await self._update_execution(ExecutionStatus.IDLE)
        elif kind == "failed":
            await self._update_execution(ExecutionStatus.FAILED)
            await self._update_execution(ExecutionStatus.IDLE)
            await self._report_round_failure(round_id, result)

    async def _report_round_failure(self, round_id: int, result: Optional[dict]) -> None:
        """Report one retry-exhausted crash death to the leader mailbox.

        Only rounds marked ``failure_kind == "round_died"`` report: those are
        crash deaths whose retry is exhausted (the harness give-up exit),
        while structured ``task_failed`` frames (model errors) already have
        their own transient-retry and forwarding path. The harness settles
        each round once and round ids are monotonically increasing, so one
        failed event reaches this method once per round; no de-duplication
        is needed here. Delivery is best-effort so a broken mailbox never
        breaks the stream — the report is an operational notification, not
        a gate.
        """
        sink = self._failure_report_sink
        if sink is None or not isinstance(result, dict):
            return
        if result.get("failure_kind") != "round_died":
            return
        error = str(result.get("error") or "")
        try:
            await sink(round_id, error)
        except Exception:  # noqa: BLE001 - reporting must not break the stream
            team_logger.exception(
                "[{}] failed to report round {} death to the leader mailbox",
                self._member_name() or "?",
                round_id,
            )

    async def _on_idle_settled(self) -> None:
        """Round chain ended (runtime IDLE): close on teardown, else poll/wake."""
        if self._state.team_cleaned:
            team_logger.info(
                "[{}] team_cleaned set; closing stream",
                self._member_name() or "?",
            )
            self.close_stream()
            return
        team_member = self._state.team_member
        if team_member is not None and await team_member.status() == MemberStatus.SHUTDOWN_REQUESTED:
            self.close_stream()
            return
        await self._wake_mailbox_if_interrupt_cleared()
        # Order matters, for the same reason stale-sweep runs before the
        # completion check on POLL_TASK: starting members can put the team
        # back in motion, and a completion verdict taken before that would
        # call a team done at the exact moment its members were coming up.
        if self._reconcile_member_startup is not None:
            await self._reconcile_member_startup()
        if self._request_completion_poll is not None:
            await self._request_completion_poll()

    async def _wake_mailbox_if_interrupt_cleared(self) -> None:
        """Notify owner so it can re-poll the mailbox after interrupt clears."""
        if self._wake_mailbox_callback is None:
            return
        result = self._wake_mailbox_callback()
        if asyncio.iscoroutine(result):
            await result

    # ------------------------------------------------------------------
    # Stream close / completion marker
    # ------------------------------------------------------------------

    def close_stream(self) -> None:
        """Enqueue the None sentinel that ends the member's stream loop.

        Also drops a pending team-idle marker: the stream is ending, so there
        is nobody left to read it. Covers the teardown paths that close the
        stream without going through :meth:`stop` (external ``stop_team``).
        """
        self.cancel_team_idle()
        if self.stream_queue is not None:
            self.stream_queue.put_nowait(None)

    def emit_completion_and_close(self, member_count: int, task_count: int) -> None:
        """Enqueue a team-completed marker chunk, then close the stream.

        The marker lands on ``stream_queue`` strictly before the ``None``
        sentinel, so a streaming consumer reads the completion signal before the
        stream ends. No-op when the queue is already gone.
        """
        if self.stream_queue is None:
            return
        bp = self._get_blueprint()
        member_name = bp.member_name if bp else None
        role = bp.role if bp else None
        marker = TeamOutputSchema(
            type="message",
            index=0,
            payload={
                "event_type": "team.completed",
                "member_count": member_count,
                "task_count": task_count,
            },
            source_member=member_name,
            role=role,
        )
        self.stream_queue.put_nowait(marker)
        self.close_stream()

    def schedule_team_idle(self) -> None:
        """Arm the debounced team-idle marker, replacing any pending one.

        The team has just gone quiet. Nothing is emitted yet: only if the
        quiet survives ``_TEAM_IDLE_DEBOUNCE_SECONDS`` *and* the task board is
        then found at rest does the marker land, which is what keeps a
        momentary lull between rounds from being reported as an idle team. Any
        movement in that window cancels it via :meth:`cancel_team_idle`.
        """
        self.cancel_team_idle()
        epoch = self._activity_epoch
        task = asyncio.create_task(self._emit_team_idle_after_debounce(epoch))
        self._idle_marker_task = task
        task.add_done_callback(self._on_idle_marker_done)

    def cancel_team_idle(self) -> bool:
        """Drop a team-idle marker still waiting to fire; idempotent.

        Called on any observed movement and from both stream teardown paths
        (:meth:`stop` and :meth:`close_stream`), so no timer can outlive the
        stream it would have written to. The field is cleared *before* the
        cancel so the done callback — which runs later, on the event loop —
        cannot null out a marker armed in the meantime.

        Returns:
            ``True`` if an armed idle timer was cancelled, ``False`` otherwise.
        """
        task = self._idle_marker_task
        self._idle_marker_task = None
        if task is not None and not task.done():
            task.cancel()
            return True
        return False

    def _on_idle_marker_done(self, task: asyncio.Task) -> None:
        """Clear the pending reference and surface a failed timer.

        Retrieving the exception is not optional: an unretrieved one prints
        "Task exception was never retrieved" at GC time and hides the real
        failure. Cancellation is the normal outcome here, not an error.
        """
        if self._idle_marker_task is task:
            self._idle_marker_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            team_logger.error(
                "[{}] team-idle marker task failed: {}",
                self._member_name() or "?",
                error,
            )

    async def _emit_team_idle_after_debounce(self, expected_epoch: Optional[int] = None) -> None:
        """Wait out the debounce window, then emit if the team is still at rest.

        Two conditions, checked strictly in this order: every member has held
        still for the whole window, and only then is the task board asked
        whether anything is left open. The order is not cosmetic — the board
        query is a database round-trip, and asking it while members are still
        moving would both waste it and answer a question nobody is asking yet.

        ``CancelledError`` is deliberately not caught: the cancel path wants
        the task to end *as cancelled*, and swallowing it here would both
        report a clean finish and risk holding up loop shutdown. The re-check
        of ``is_idle()`` and ``_activity_epoch`` after the async board probe
        prevents a concurrent input from being shadowed by a stale idle frame.
        """
        epoch = self._activity_epoch if expected_epoch is None else expected_epoch
        await asyncio.sleep(_TEAM_IDLE_DEBOUNCE_SECONDS)
        if self._activity_epoch != epoch:
            return
        registry = self._state.member_registry
        if registry is None or not registry.is_idle():
            return
        if self._team_quiet_callback is not None:
            self._team_quiet_callback()
        if not await self._is_task_board_settled():
            return
        if self._activity_epoch != epoch or not registry.is_idle():
            return
        snapshot = registry.snapshot()
        team_logger.info(
            "[{}] team went idle: {}",
            self._member_name() or "?",
            snapshot,
        )
        self.emit_team_idle(snapshot, activity_epoch=epoch)

    async def _is_task_board_settled(self) -> bool:
        """Return whether the task board leaves nothing for the team to do.

        Delegates to the injected probe, which answers True for a board whose
        every task is terminal *and* for an empty board — a team that was
        never given tasks is idle the moment its members stop, and demanding a
        task there would make the marker unreachable. Without a probe (any
        non-leader) the question is unanswerable, so the member view is taken
        as the whole answer.

        Returns:
            True when nothing is left open, False when work remains.
        """
        if self._task_board_probe is None:
            return True
        return await self._task_board_probe()

    def emit_team_idle(
        self,
        members: dict[str, str],
        *,
        activity_epoch: Optional[int] = None,
    ) -> None:
        """Enqueue a team-idle marker chunk; the stream stays open.

        Unlike :meth:`emit_completion_and_close` this is not a terminal
        signal — the team has merely gone quiet (no member is running) and may
        well be woken again by the next message. The consumer reads it as
        "nothing is moving right now"; the roster snapshot says who is in what
        status so it needs no follow-up query. No-op when the queue is gone
        (paused / torn-down member).

        Args:
            members: Member name to status value for the whole roster.
            activity_epoch: Stream activity epoch captured when idle started.
        """
        if self.stream_queue is None:
            return
        epoch = self._activity_epoch if activity_epoch is None else activity_epoch
        bp = self._get_blueprint()
        marker = TeamOutputSchema(
            type="message",
            index=0,
            payload={
                "event_type": "team.idle",
                "member_count": len(members),
                "members": members,
                "stream_id": self._stream_id,
                "activity_epoch": epoch,
            },
            source_member=bp.member_name if bp else None,
            role=bp.role if bp else None,
        )
        self.stream_queue.put_nowait(marker)

    def emit_goal_blocked(self, reason: str) -> None:
        """Enqueue a goal-blocked marker chunk; the stream stays open.

        The leader's goal stopped driving itself (it hit a limit, or was
        assessed as stuck) while the user's request is still unmet. The team
        is not complete; the consumer decides whether to send more input.

        Args:
            reason: Why the goal blocked, as given by its last assessment.
        """
        if self.stream_queue is None:
            return
        bp = self._get_blueprint()
        marker = TeamOutputSchema(
            type="message",
            index=0,
            payload={"event_type": "team.goal.blocked", "reason": reason},
            source_member=bp.member_name if bp else None,
            role=bp.role if bp else None,
        )
        self.stream_queue.put_nowait(marker)

    def emit_team_recovered(self) -> None:
        """Enqueue the recovered-team marker chunk; the stream stays open.

        Emitted at the tail of ``CoordinationKernel.start`` (leader streams
        only): the session state has been bound (restored from the
        checkpoint on recovery paths), the bus is subscribed, the harness
        is started and any paused round has been resumed -- everything a
        consumer needs before interacting. No-op when the queue is gone.
        """
        if self.stream_queue is None:
            return
        bp = self._get_blueprint()
        marker = TeamOutputSchema(
            type="message",
            index=0,
            payload={"event_type": "team.recovered"},
            source_member=bp.member_name if bp else None,
            role=bp.role if bp else None,
        )
        self.stream_queue.put_nowait(marker)

    # ------------------------------------------------------------------
    # Cancel / abort (forwarded to the runtime; status follows round events)
    # ------------------------------------------------------------------

    async def cancel_agent(self) -> None:
        """Hard-cancel the in-flight round (rollback to last boundary)."""
        harness = self._resources.harness
        if harness is not None:
            await harness.abort(immediate=True)

    async def cooperative_cancel(self) -> None:
        """Ask the in-flight round to finish gracefully (no rollback)."""
        harness = self._resources.harness
        if harness is not None:
            await harness.abort(immediate=False)

    async def pause_agent(self) -> None:
        """Pause the in-flight round at its nearest inner iteration boundary.

        Unlike :meth:`cancel_agent`, the round is preserved: a parked model call
        is interrupted and rewound to the previous boundary, while a running
        iteration's tools finish first. :meth:`resume_agent` continues it.
        """
        harness = self._resources.harness
        if harness is not None:
            await harness.pause()

    async def resume_agent(
        self,
        *,
        query: str | None = None,
        replay_query: bool = False,
    ) -> None:
        """Continue a paused round in place, from its preserved context.

        ``query`` drives a cold resume (the harness was rebuilt and its context
        restored from a checkpoint); a warm resume needs none.
        """
        harness = self._resources.harness
        if harness is not None:
            if replay_query:
                await harness.resume(query=query, replay_query=True)
            else:
                await harness.resume(query=query)

    async def drain_agent_task(self) -> None:
        """Tear down the in-flight round during lifecycle stop / teardown.

        Hard-cancels the round: used by ``stop`` / ``destroy``, where it is being
        discarded outright. A lifecycle *pause* must not come here — it routes
        through :meth:`pause_agent`, which stops at a clean iteration boundary
        and keeps the round resumable.
        """
        await self.cancel_agent()

    # ------------------------------------------------------------------
    # Interrupt-resume queries (forwarded to the runtime)
    # ------------------------------------------------------------------

    def has_pending_interrupt(self) -> bool:
        """Return whether the runtime is waiting on an interrupt resume."""
        harness = self._resources.harness
        if harness is None:
            return False
        return harness.has_pending_interrupt()

    def is_valid_interrupt_resume(self, user_input: Any) -> bool:
        """Return whether ``user_input`` resolves the runtime's pending interrupt."""
        harness = self._resources.harness
        if harness is None:
            return False
        return harness.is_pending_interrupt_resume_valid(user_input)

    def is_agent_running(self) -> bool:
        """Return whether the runtime has an active round (phase RUNNING)."""
        harness = self._resources.harness
        return harness is not None and harness.state is HarnessState.RUNNING

    def has_in_flight_round(self) -> bool:
        """Return whether a round is in flight (phase RUNNING)."""
        return self.is_agent_running()
