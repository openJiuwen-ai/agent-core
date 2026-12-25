# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Stream + status adaptation for TeamAgent over a MemberRuntime.

The runtime (NativeHarness supervisor, or an external CLI runtime) owns round
driving and input delivery. This controller only:

- forwards ``runtime.outputs()`` chunks — tagged as ``TeamOutputSchema`` — into
  the member's ``stream_queue`` and to fan-out observers;
- maps the runtime's phase/round events onto MemberStatus / ExecutionStatus;
- forwards cancel/abort to the runtime.

It no longer drives rounds or re-starts itself: the single-supervisor model
in the runtime makes those obsolete. It does, however, queue interrupt resumes
that arrive while a round is busy executing a prior tool in the same turn (see
``resume_interrupt`` / ``_drain_pending_interrupt_resumes``).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Optional,
)

from openjiuwen.agent_teams.harness.state import HarnessState
from openjiuwen.agent_teams.schema.status import (
    ExecutionStatus,
    MemberStatus,
)
from openjiuwen.agent_teams.schema.stream import TeamOutputSchema
from openjiuwen.core.common.logging import set_member_id, team_logger
from openjiuwen.core.foundation.llm.timeout import first_chunk_deadline_reached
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
# ``[code] ...`` prefix. A full first-frame timeout is terminal even for 181001.
# HTTP 403 content-audit failures are also terminal on the first occurrence.
# For retryable failures, the forwarder swallows the remaining chunks and sends
# a retry query. Otherwise the consumer receives the original failure.
_MAX_RETRY_ATTEMPTS = 10
_RETRYABLE_ERROR_CODES = {181001}
_RETRY_QUERY = "刚才有异常状况，继续执行"
_TASK_FAILED_PAYLOAD_TYPE = "task_failed"
_ERROR_CODE_PATTERN = re.compile(r"^\[(\d+)\]")
_HTTP_403_MARKER = "Error code: 403"
# Relay already treats this MaaS wording as sensitive_input / OA.05001001.
_SENSITIVE_AUDIT_PHRASE = "may contain sensitive information"
_MODELARTS_SENSITIVE_INPUT_CODE = "ModelArts.81011"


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


def _is_terminal_sensitive_403(code: int | None, text: str) -> bool:
    """Return True when 181001 wraps a 403 content-audit rejection.

    Retrying the same prompt cannot change an upstream audit decision, so the
    first failure must pass through as ``task_failed``.
    """
    if code != 181001 or _HTTP_403_MARKER not in text:
        return False
    lowered = text.lower()
    return _SENSITIVE_AUDIT_PHRASE in lowered or _MODELARTS_SENSITIVE_INPUT_CODE in text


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
        flush_pending_board_survey_callback: Optional[Callable[[], Awaitable[None]]] = None,
    ):
        self._get_blueprint = blueprint_getter
        self._state = state
        self._resources = resources
        self._update_status = status_updater
        self._update_execution = execution_updater
        self._wake_mailbox_callback = wake_mailbox_callback
        # Fired at round-chain end (runtime back to IDLE) with no pending work.
        # The leader wires it to enqueue a POLL_TASK so team completion is
        # re-evaluated immediately; teammates pass None.
        self._request_completion_poll = request_completion_poll_callback
        # Teammate board surveys deferred while BUSY are flushed here (F_85).
        self._flush_pending_board_survey = flush_pending_board_survey_callback

        self.stream_queue: Optional[asyncio.Queue] = None
        # Observers fan-out chunks to external consumers (e.g. leader's
        # stream_queue receiving a teammate's chunks). Empty by default;
        # SpawnManager wires entries when a teammate is spawned in-process.
        self._chunk_observers: list[ChunkObserver] = []
        # Background task pumping runtime.outputs() into the stream; per cycle.
        self._forward_task: Optional[asyncio.Task] = None
        # Interrupt resumes that arrived while a round was busy executing a
        # prior permission-gated tool in the same turn (the 2nd of N approvals).
        # Drained by _drain_pending_interrupt_resumes when the round settles on
        # the matching ask. Guarded by _interrupt_lock.
        self._pending_interrupt_resumes: list[Any] = []
        self._interrupt_lock = asyncio.Lock()
        self._drain_task: Optional[asyncio.Task] = None
        self._drain_requested = False
        # F_85 board flush + completion poll scheduled off the supervisor
        # ``on_state`` path (same discipline as ``_drain_task``): never
        # ``await harness.send`` inside the IDLE callback or the supervisor
        # deadlocks waiting for its own ``_CmdSend`` ack.
        self._idle_followup_task: Optional[asyncio.Task] = None
        self._interrupt_resume_cancel_depth = 0
        self._interrupt_resume_waiting_for_idle = False
        self._terminal_interrupt_resume_closed = False
        # Transient-retry state (per cycle): attempts so far, and whether to
        # swallow the remaining chunks of a round that emitted a retryable
        # task_failed (reset when the next round starts).
        self._retry_attempt: int = 0
        self._swallow_failed_round: bool = False
        # Last task_failed text in this cycle. Identical 181001 + HTTP 400
        # texts mean a deterministic parameter error — stop redriving.
        self._last_failed_text: str = ""

    def _member_name(self) -> Optional[str]:
        bp = self._get_blueprint()
        return bp.member_name if bp else None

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
        returned untouched. Non-OutputSchema chunks are tagged in place when
        their attribution fields are missing.
        """
        bp = self._get_blueprint()
        member_name = bp.member_name if bp else None
        role = bp.role if bp else None
        if not member_name:
            return chunk
        if isinstance(chunk, OutputSchema):
            if isinstance(chunk, TeamOutputSchema):
                if chunk.source_member == member_name and chunk.role == role:
                    return chunk
                return chunk.model_copy(update={"source_member": member_name, "role": role})
            return TeamOutputSchema.from_output(chunk, source_member=member_name, role=role)
        try:
            if getattr(chunk, "role", None) is None:
                object.__setattr__(chunk, "role", role)
            if getattr(chunk, "source_member", None) is None:
                object.__setattr__(chunk, "source_member", member_name)
        except (AttributeError, TypeError):
            pass
        return chunk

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
        self._interrupt_resume_waiting_for_idle = False
        self._terminal_interrupt_resume_closed = False
        self._retry_attempt = 0
        self._swallow_failed_round = False
        self._last_failed_text = ""
        await harness.subscribe(on_state=self._map_state, on_round=self._map_round)
        if self._forward_task is None or self._forward_task.done():
            self._forward_task = asyncio.create_task(self._forward_outputs())

    async def stop(self) -> None:
        """Stop the output forwarder. The runtime unregisters its own events."""
        self._terminal_interrupt_resume_closed = True
        drain = self._detach_pending_interrupt_resumes()
        followup = self._detach_idle_followup_task()
        await self._await_detached_interrupt_drains([drain, followup])
        task = self._forward_task
        self._forward_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _interrupt_resume_closed(self) -> bool:
        return (
            self._terminal_interrupt_resume_closed
            or self._interrupt_resume_waiting_for_idle
            or self._interrupt_resume_cancel_depth > 0
        )

    def _detach_pending_interrupt_resumes(self) -> asyncio.Task | None:
        """Synchronously clear approvals and detach their owned drain."""
        self._drain_requested = False
        self._pending_interrupt_resumes.clear()
        drain = self._drain_task
        self._drain_task = None
        if drain is not None and drain is not asyncio.current_task() and not drain.done():
            drain.cancel()
        return drain

    def _detach_idle_followup_task(self) -> asyncio.Task | None:
        """Cancel a deferred idle flush/completion worker if still running."""
        followup = self._idle_followup_task
        self._idle_followup_task = None
        if followup is not None and followup is not asyncio.current_task() and not followup.done():
            followup.cancel()
        return followup

    @staticmethod
    async def _await_detached_interrupt_drains(drains: list[asyncio.Task | None]) -> None:
        """Reap detached workers without hiding cancellation of this caller."""
        current = asyncio.current_task()
        if current is not None and current.cancelling() > 0:
            return
        seen: set[asyncio.Task] = set()
        for drain in drains:
            if drain is None or drain is current or drain in seen:
                continue
            seen.add(drain)
            try:
                await drain
            except asyncio.CancelledError:
                if current is not None and current.cancelling() > 0:
                    raise
            except Exception:
                team_logger.exception("Detached interrupt resume drain failed during cleanup")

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
        identical_deterministic_400 = (
            code == 181001
            and "Error code: 400" in text
            and text == self._last_failed_text
        )
        metadata = getattr(chunk.payload, "metadata", None)
        details = metadata.get("error_details") if isinstance(metadata, dict) else None
        terminal_failure = (
            identical_deterministic_400
            or _is_terminal_sensitive_403(code, text)
            or first_chunk_deadline_reached(details)
        )
        can_retry = code in _RETRYABLE_ERROR_CODES and self._retry_attempt < _MAX_RETRY_ATTEMPTS
        if harness is not None and can_retry and not terminal_failure:
            self._last_failed_text = text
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
        self._last_failed_text = text
        team_logger.error(
            "DeepAgent round failed (code=%s, attempts=%d): %s",
            code,
            self._retry_attempt,
            text,
        )
        # 重试耗尽：失败必须透传到消费端。_swallow_failed_round 上一轮重试时置位，
        # 不复位的话 _forward_outputs 会把这条终结性 task_failed 一并吞掉。
        self._swallow_failed_round = False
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

    async def _map_round(self, kind: str, result: Optional[dict] = None) -> None:
        """Map a runtime round event onto ExecutionStatus, walking legal edges."""
        _ = result
        if kind == "started":
            self._swallow_failed_round = False
            await self._update_execution(ExecutionStatus.STARTING)
            await self._update_execution(ExecutionStatus.RUNNING)
        elif kind == "finished":
            # Successful round ends the identical-400 streak so a later, unrelated
            # failure with the same text can still get one retry attempt.
            self._last_failed_text = ""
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

    async def _on_idle_settled(self) -> None:
        """Round chain ended (runtime IDLE): close on teardown, else poll/wake."""
        self._interrupt_resume_waiting_for_idle = False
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
        # Never wait for _interrupt_lock on the supervisor's callback path:
        # its owner may be awaiting a send ACK from that same supervisor.
        # Defer both delivery and orphan cleanup, checking the current runtime
        # state after the worker acquires the lock.
        if self._pending_interrupt_resumes and not self._interrupt_resume_closed():
            self._drain_requested = True
            if self._drain_task is None or self._drain_task.done():
                self._drain_task = asyncio.create_task(self._run_pending_interrupt_resumes())
        await self._wake_mailbox_if_interrupt_cleared()
        # Board flush + completion poll must leave the supervisor callback
        # (F_85 deadlock fix). ``flush`` may ``await harness.send``; doing that
        # inline in ``on_state(IDLE)`` blocks the supervisor from processing
        # the ``_CmdSend`` ack. Same discipline as interrupt-resume drain:
        # schedule a task, keep flush-before-completion order inside it.
        needs_followup = (
            self._flush_pending_board_survey is not None
            or self._request_completion_poll is not None
        )
        if needs_followup and (self._idle_followup_task is None or self._idle_followup_task.done()):
            self._idle_followup_task = asyncio.create_task(
                self._run_idle_settled_followups(),
                name=f"idle-followups:{self._member_name() or '?'}",
            )

    async def _run_idle_settled_followups(self) -> None:
        """Flush a deferred board survey, then request completion poll.

        Runs off the supervisor ``on_state`` path so ``harness.send`` can be
        acked. Re-checks IDLE / cleaned before work: a concurrent abort or a
        follow-up round started elsewhere must not race a stale settle.
        """
        try:
            harness = self._resources.harness
            if harness is None or harness.state is not HarnessState.IDLE:
                return
            if self._state.team_cleaned:
                return
            if self._flush_pending_board_survey is not None:
                await self._flush_pending_board_survey()
            if self._request_completion_poll is not None:
                await self._request_completion_poll()
        except Exception as exc:
            # CancelledError is BaseException on 3.11+ and propagates past this
            # handler; do not catch-and-reraise it (G.ERR.13 / codecheck).
            team_logger.warning(
                "[{}] idle settled follow-ups failed: {}",
                self._member_name() or "?",
                exc,
            )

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
        """Enqueue the None sentinel that ends the member's stream loop."""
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

    # ------------------------------------------------------------------
    # Cancel / abort (forwarded to the runtime; status follows round events)
    # ------------------------------------------------------------------

    async def cancel_agent(self) -> None:
        """Hard-cancel the in-flight round (rollback to last boundary)."""
        await self._cancel_with_interrupt_closure(immediate=True)

    async def cooperative_cancel(self, *, terminal: bool = False) -> None:
        """Gracefully abort; terminal callers remain closed until next start."""
        await self._cancel_with_interrupt_closure(immediate=False, terminal=terminal)

    @staticmethod
    def _terminal_drain_complete(harness: Any) -> bool:
        if harness.state is not HarnessState.TERMINATED:
            return False
        # A crashed supervisor can terminate before its execution task exits.
        if getattr(harness, "active_round", None) is not None:
            raise RuntimeError("Terminated harness still has an undrained active round")
        return True

    async def _cancel_with_interrupt_closure(
        self,
        *,
        immediate: bool,
        terminal: bool = False,
        allow_terminated: bool = False,
    ) -> None:
        harness = self._resources.harness
        self._interrupt_resume_cancel_depth += 1
        self._interrupt_resume_waiting_for_idle = True
        if terminal:
            self._terminal_interrupt_resume_closed = True
        drains = [
            self._detach_pending_interrupt_resumes(),
            self._detach_idle_followup_task(),
        ]
        try:
            if harness is not None:
                # Lifecycle teardown may follow round-end harness.stop(). Keep
                # ordinary cancel semantics, but make teardown safe to retry.
                if allow_terminated and self._terminal_drain_complete(harness):
                    return
                try:
                    await harness.abort(immediate=immediate)
                except Exception:
                    if not allow_terminated or not self._terminal_drain_complete(harness):
                        raise
                if allow_terminated:
                    self._terminal_drain_complete(harness)
        finally:
            drains.append(self._detach_pending_interrupt_resumes())
            drains.append(self._detach_idle_followup_task())
            try:
                await self._await_detached_interrupt_drains(drains)
            finally:
                if harness is None or harness.state in (HarnessState.IDLE, HarnessState.TERMINATED):
                    self._interrupt_resume_waiting_for_idle = False
                self._interrupt_resume_cancel_depth -= 1

    async def pause_agent(self) -> None:
        """Pause the in-flight round at its nearest inner iteration boundary.

        Unlike :meth:`cancel_agent`, the round is preserved: a parked model call
        is interrupted and rewound to the previous boundary, while a running
        iteration's tools finish first. :meth:`resume_agent` continues it.
        """
        harness = self._resources.harness
        if harness is not None:
            await harness.pause()

    async def resume_agent(self, *, query: str | None = None) -> None:
        """Continue a paused round in place, from its preserved context.

        ``query`` drives a cold resume (the harness was rebuilt and its context
        restored from a checkpoint); a warm resume needs none.
        """
        harness = self._resources.harness
        if harness is not None:
            await harness.resume(query=query)

    async def drain_agent_task(self) -> None:
        """Tear down the in-flight round during lifecycle stop / teardown.

        Hard-cancels the round: used by ``stop`` / ``destroy``, where it is being
        discarded outright. A lifecycle *pause* must not come here — it routes
        through :meth:`pause_agent`, which stops at a clean iteration boundary
        and keeps the round resumable.
        """
        await self._cancel_with_interrupt_closure(immediate=True, terminal=True, allow_terminated=True)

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

    async def resume_interrupt(self, user_input: Any) -> str:
        """Resume a pending HITL interrupt, or queue it when the round is busy.

        When the leader emits N permission-gated tool calls in one turn, the
        user may approve the 2nd while the 1st is still executing — before the
        round has re-committed the 2nd tool's interrupt. That approval cannot
        be delivered yet (no matching pending interrupt) and must not be
        dropped, so it is queued here and drained by
        ``_drain_pending_interrupt_resumes`` when the round settles on the
        matching ask.

        Returns ``"delivered"``, ``"queued"``, or ``"dropped"`` (stale: no
        pending interrupt and no in-flight round).
        """
        async with self._interrupt_lock:
            if self._interrupt_resume_closed():
                return "dropped"
            if self.is_valid_interrupt_resume(user_input):
                harness = self._resources.harness
                if harness is not None:
                    await harness.send(user_input)
                return "delivered"
            if self.has_in_flight_round():
                self._pending_interrupt_resumes.append(user_input)
                team_logger.info(
                    "[{}] queued interrupt resume (round in flight)",
                    self._member_name() or "?",
                )
                return "queued"
            team_logger.info(
                "[{}] dropping stale interrupt resume input (no pending "
                "interrupt, no in-flight round)",
                self._member_name() or "?",
            )
            return "dropped"

    async def _run_pending_interrupt_resumes(self) -> None:
        """Retain IDLE notifications arriving while a previous send awaits ACK."""
        while self._drain_requested and not self._interrupt_resume_closed():
            self._drain_requested = False
            await self._drain_pending_interrupt_resumes()

    async def _drain_pending_interrupt_resumes(self) -> None:
        """Deliver the next queued interrupt resume whose ask the round reached.

        Triggered when a round settles (IDLE) with a pending interrupt: the
        just-committed interrupt state may now match a previously-queued approval
        whose ``tool_call_id`` was not yet pending when it arrived. Deliver at
        most ONE per pass: a delivery starts a resume round that clears the
        interrupt slot, so any later queued approvals become invalid until the
        round re-commits their ask (drained on the next IDLE settle).

        The whole pick + re-check + send runs under ``_interrupt_lock`` so a
        concurrent ``resume_interrupt`` (delivered branch) cannot start a
        competing send for the same slot while the drain is mid-flight. This is
        safe because the supervisor's ``on_state`` callback never awaits this
        task or this lock, leaving it free to process the ``_CmdSend`` ack.
        """
        async with self._interrupt_lock:
            if self._interrupt_resume_closed() or not self._pending_interrupt_resumes:
                return
            harness = self._resources.harness
            if harness is None or harness.state is not HarnessState.IDLE:
                return
            if not self.has_pending_interrupt():
                self._pending_interrupt_resumes.clear()
                team_logger.info(
                    "[{}] dropped orphaned queued interrupt resumes (round ended without re-committing their ask)",
                    self._member_name() or "?",
                )
                return
            deliverable = None
            remaining: list[Any] = []
            for candidate in self._pending_interrupt_resumes:
                if deliverable is None and self.is_valid_interrupt_resume(candidate):
                    deliverable = candidate
                else:
                    remaining.append(candidate)
            self._pending_interrupt_resumes = remaining
            if deliverable is None:
                return
            # Re-check immediately before sending: the slot may have been
            # cleared between the IDLE settle and now (a competing send or a
            # round that already consumed the interrupt). The lock guards the
            # queue, but the slot itself is cleared by the supervisor's round
            # execution outside this lock, so the re-check is still meaningful.
            if not self.is_valid_interrupt_resume(deliverable):
                self._pending_interrupt_resumes.insert(0, deliverable)
                return
            try:
                await harness.send(deliverable)
            except Exception:
                # Do NOT re-queue: a send failure means the harness is gone,
                # so the next IDLE settle (which would re-drain) will never
                # fire — re-queueing would stall indefinitely. The approval is
                # moot against an unavailable harness.
                team_logger.warning(
                    "[{}] queued interrupt resume delivery failed; dropping",
                    self._member_name() or "?",
                    exc_info=True,
                )
