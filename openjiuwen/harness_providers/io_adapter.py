# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Project a ``HarnessProtocol`` onto the DeepAgent input/output contract.

DeepAgent hosts speak a narrow dialect: inputs are user text or an
``InteractiveInput`` answering a pending interrupt; outputs are
``OutputSchema`` chunks (``llm_output`` / ``llm_reasoning`` / ``tool_call`` /
``tool_result`` / ``__interaction__``, and ``todo.updated`` / ``subagent_updated`` /
``subagent_activity`` / ``file.delivered`` / ``references.updated`` for the provider
items checked in :mod:`openjiuwen.harness_providers.item_projection`).
:class:`HarnessIOAdapter` translates
that dialect to and from the provider-neutral protocol so any third-party
harness can be driven exactly like an in-process DeepAgent.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any, AsyncIterator, Awaitable, Callable

from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.common.logging import LazyLogger, LogManager
from openjiuwen.core.controller.schema.controller_output import ControllerOutputChunk, ControllerOutputPayload
from openjiuwen.core.controller.schema.dataframe import TextDataFrame
from openjiuwen.core.controller.schema.event import EventType
from openjiuwen.core.session.interaction.interaction import InteractionOutput
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.core.single_agent.interrupt.answers import interrupt_answer
from openjiuwen.core.single_agent.interrupt.response import InterruptKind
from openjiuwen.core.single_agent.interrupt.state import PendingInterrupt, match_answers
from openjiuwen.harness_protocol import (
    TERMINAL_TURN_EVENT_KINDS,
    AbortMode,
    DeliveryMode,
    DynamicToolCallRequest,
    DynamicToolCallResponse,
    HarnessCapability,
    HarnessContext,
    HarnessEvent,
    HarnessInput,
    HarnessInteractionRequest,
    HarnessInteractionResponse,
    HarnessMcpControl,
    HarnessModelControl,
    HarnessProtocol,
    HarnessState,
    HarnessStateError,
    HostCapability,
    InteractionCancelReason,
    InteractionResponseStatus,
    ItemEventKind,
    ItemLifecycleEvent,
    McpElicitationRequest,
    McpElicitationResponse,
    McpServerConfig,
    ModelSelection,
    OutputChannel,
    OutputEvent,
    OutputOperation,
    ProviderInteractionRequest,
    ProviderInteractionResponse,
    SendReceipt,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApprovalResponse,
    ToolGateway,
    ToolInvocation,
    TurnEventKind,
    TurnLifecycleEvent,
    UnsupportedHarnessCapabilityError,
    UsageUpdatedEvent,
    UsageUpdateMode,
    UserInputRequest,
    UserInputResponse,
    json_value_to_builtin,
)
from openjiuwen.harness_providers.item_projection import (
    FILE_DELIVERED,
    FILE_ITEM,
    REFERENCE_ITEM,
    REFERENCES_UPDATED,
    SUBAGENT_ITEM,
    TODO_ITEM,
    TODO_UPDATED,
    file_payload,
    reference_payload,
    subagent_chunk,
    todo_payload,
)

logger = LazyLogger(lambda: LogManager.get_logger("harness_providers"))

EventObserver = Callable[[HarnessEvent], Awaitable[None]]
ProviderInteractionHandler = Callable[[ProviderInteractionRequest], Awaitable[ProviderInteractionResponse]]
INTERACTIVE_INPUT_KIND = "interactive_input"
TURN_LIFECYCLE = "turn_lifecycle"
_END: Any = object()


class _OutputIterator:
    """Wrap an asyncio queue as a single-consumer async iterator."""

    __slots__ = ("_queue",)

    def __init__(self, queue: asyncio.Queue[Any]) -> None:
        self._queue = queue

    def __aiter__(self) -> "_OutputIterator":
        return self

    async def __anext__(self) -> Any:
        item = await self._queue.get()
        if item is _END:
            raise StopAsyncIteration
        return item


@dataclasses.dataclass(slots=True)
class _PendingInteraction:
    request: HarnessInteractionRequest
    future: asyncio.Future[HarnessInteractionResponse]


class HarnessIOAdapter:
    """DeepAgent-style facade over one ``HarnessProtocol`` instance.

    The adapter owns the single continuous ``events()`` consumer, projects
    provider events onto ``OutputSchema`` chunks, and acts as the host
    ``HarnessInteractionHandler`` so a ``UserInputRequest`` surfaces as an
    ``__interaction__`` chunk that an ``InteractiveInput`` later resolves.

    Args:
        harness: The protocol implementation to drive.
        event_observer: Optional coroutine invoked with every raw event before
            projection (lifecycle callbacks, telemetry bridges).
        emit_turn_lifecycle: Project turn start and terminal events onto the
            output queue when ``True``. Defaults to ``False`` for compatibility.
        emit_turn_failure: Project a failed turn as the ``task_failed`` frame a
            DeepAgent round emits, so a consumer that already renders those
            sees the failure. For a host with nowhere else to report it.
            Ignored when ``emit_turn_lifecycle`` already reports every turn.
        emit_turn_answer: Project a finished turn's final output as the
            ``answer`` chunk a DeepAgent round ends with, so a consumer that
            commits a reply on that chunk commits this one. Ignored when
            ``emit_turn_lifecycle`` already reports every turn.
        auto_approve_tools: When ``True`` provider tool-approval requests are
            allowed without asking; when ``False`` they surface as
            ``__interaction__`` chunks resolved by ``{"approved": bool}``.
            An approval an agent's own interrupt asks for (its
            ``provider_data`` carries an ``interrupt_id``) always surfaces.
        stop_on_unsupported_force_abort: Stop the whole cycle when the host asks
            for an immediate abort the provider cannot deliver.
        provider_interaction_handler: Optional coroutine answering provider
            extension requests. When set the adapter declares
            ``HostCapability.PROVIDER_INTERACTION``; otherwise every
            ``ProviderInteractionRequest`` is declined.
    """

    def __init__(
        self,
        harness: HarnessProtocol,
        *,
        event_observer: EventObserver | None = None,
        emit_turn_lifecycle: bool = False,
        emit_turn_failure: bool = False,
        emit_turn_answer: bool = False,
        auto_approve_tools: bool = True,
        stop_on_unsupported_force_abort: bool = False,
        provider_interaction_handler: ProviderInteractionHandler | None = None,
    ) -> None:
        self._harness = harness
        self._event_observer = event_observer
        self._emit_turn_lifecycle = emit_turn_lifecycle
        self._emit_turn_failure = emit_turn_failure
        self._emit_turn_answer = emit_turn_answer
        self._auto_approve_tools = auto_approve_tools
        self._provider_interaction_handler = provider_interaction_handler
        self._stop_on_unsupported_force_abort = stop_on_unsupported_force_abort
        self._output_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._event_task: asyncio.Task[None] | None = None
        self._provider_stopped = True
        self._stopped = True
        self._output_index = 0
        # Output ids are only unique within a turn (Claude numbers messages
        # per turn), so both buffers start over when a turn starts.
        self._output_text: dict[str, str] = {}
        # Answer text emitted since the turn started or its last tool call:
        # the reply segment a host shows as one bubble.
        self._answer_segment: list[str] = []
        # Whether the turn streamed any answer text at all. Once it has, the
        # provider's ``final_output`` may only be that text again (Claude
        # falls back to the last text it saw), so it never stands in for an
        # empty closing segment.
        self._turn_streamed_answer = False
        self._pending: dict[str, _PendingInteraction] = {}
        self._tool_gateway: ToolGateway | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._host_session_id = ""
        self._cwd: str | None = None
        self._usage_totals: dict[tuple[str, str], dict[str, int]] = {}
        self._usage_sequences: dict[tuple[str, str], int] = {}

    # ------------------------------------------------------------------
    # Read-only surface
    # ------------------------------------------------------------------

    @property
    def harness(self) -> HarnessProtocol:
        return self._harness

    @property
    def stopped(self) -> bool:
        """Report whether the adapter has finished closing its output stream."""
        return self._stopped

    @property
    def producers_stopped(self) -> bool:
        """Report whether provider Stop succeeded and the event pump has exited."""
        task = self._event_task
        return self._provider_stopped and (task is None or task.done())

    @property
    def state(self) -> HarnessState:
        return self._harness.state

    @property
    def session_id(self) -> str | None:
        return self._harness.provider_session_id

    @property
    def pending_interrupt_ids(self) -> tuple[str, ...]:
        """Return the ids of interactions waiting for an ``InteractiveInput``."""
        return tuple(self._pending)

    def has_pending_interrupt(self) -> bool:
        return bool(self._pending)

    def is_pending_interrupt_resume_valid(self, user_input: Any) -> bool:
        """Return whether ``user_input`` answers at least one pending interaction."""
        if not isinstance(user_input, InteractiveInput) or not self._pending:
            return False
        if user_input.raw_inputs is not None:
            return len(self._pending) == 1
        return bool(self._matched_answers(user_input))

    def _matched_answers(self, user_input: InteractiveInput) -> dict[str, Any]:
        # A pending interaction is keyed by its request id; callers may answer
        # it with update() or answer(), or with update(tool_call_id) when the
        # provider names the call (the native harness does).
        pending: list[PendingInterrupt] = []
        for request_id, interaction in self._pending.items():
            pending.append(PendingInterrupt(request_id, request_id, ""))
            call_id = interaction.request.provider_data.get("tool_call_id")
            if call_id and call_id != request_id:
                pending.append(PendingInterrupt(request_id, call_id, ""))
        return match_answers(user_input, pending).answers

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def prepare_context(self, context: HarnessContext) -> HarnessContext:
        """Return ``context`` with this adapter installed as the interaction host."""
        capabilities = set(context.host_capabilities) | {HostCapability.USER_INPUT}
        if not self._auto_approve_tools:
            capabilities.add(HostCapability.TOOL_APPROVAL)
        if self._provider_interaction_handler is not None:
            capabilities.add(HostCapability.PROVIDER_INTERACTION)
        if context.tools is not None:
            capabilities.update({HostCapability.NATIVE_TOOL_GATEWAY, HostCapability.DYNAMIC_TOOL_CALL})
        self._tool_gateway = context.tools
        interactions = context.interactions if context.interactions is not None else self
        return dataclasses.replace(
            context,
            host_capabilities=frozenset(capabilities),
            interactions=interactions,
        )

    async def start(self, context: HarnessContext) -> None:
        """Start the provider cycle and its single continuous event pump."""
        async with self._lifecycle_lock:
            if not self._stopped:
                raise HarnessStateError("harness IO adapter is already started")
            self._output_queue = asyncio.Queue()
            self._output_index = 0
            self._output_text.clear()
            self._usage_totals.clear()
            self._usage_sequences.clear()
            prepared = self.prepare_context(context)
            self._host_session_id = context.host_session_id
            self._cwd = context.cwd
            try:
                await self._harness.start(prepared)
                cursor = self._harness.events()
            except BaseException:
                await self._safe_stop_harness()
                raise
            self._provider_stopped = False
            self._stopped = False
            self._event_task = asyncio.create_task(
                self._pump_events(cursor),
                name=f"harness_io_adapter_events[{context.agent_name}]",
            )

    async def stop(self) -> None:
        """Stop the provider and close the projected output stream."""
        if asyncio.current_task() is self._event_task:
            raise HarnessStateError("event observers must schedule adapter stop from a separate task")
        async with self._lifecycle_lock:
            if self._stopped:
                return
            self._fail_pending(InteractionCancelReason.HARNESS_STOPPED)
            if not self._provider_stopped:
                await self._harness.stop()
                self._provider_stopped = True
            task = self._event_task
            if task is not None and not task.cancelled():
                try:
                    await task
                except Exception:
                    logger.exception("harness IO adapter event pump failed during stop")
            self._event_task = None
            self._output_queue.put_nowait(_END)
            self._stopped = True

    async def _safe_stop_harness(self) -> None:
        try:
            await self._harness.stop()
        except Exception:
            logger.exception("harness cleanup failed after start")

    def outputs(self) -> AsyncIterator[OutputSchema]:
        """Return the queue-backed single-consumer output iterator."""
        return _OutputIterator(self._output_queue)

    # ------------------------------------------------------------------
    # Inputs
    # ------------------------------------------------------------------

    async def send(self, content: Any, *, immediate: bool = False) -> SendReceipt | None:
        """Deliver user text, a raw ``HarnessInput`` or an interrupt answer.

        Returns the provider receipt for a queued or steered input, and
        ``None`` when an ``InteractiveInput`` merely resolved pending
        interactions without reaching the provider.
        """
        if isinstance(content, InteractiveInput):
            resolved = self._resolve_pending(content)
            if resolved:
                return None
            external_input = HarnessInput(
                content=content.model_dump(mode="json"),
                metadata={"kind": INTERACTIVE_INPUT_KIND},
            )
        else:
            external_input = to_harness_input(content)
        mode = self.delivery_mode(immediate=immediate)
        try:
            return await self._harness.send(external_input, mode=mode)
        except HarnessStateError:
            # A terminal event may win the race after a RUNNING snapshot but
            # before provider STEER acceptance.  Retry only when the provider
            # confirms it is now IDLE; a rejected command was not accepted.
            if mode is not DeliveryMode.STEER or self._harness.state is not HarnessState.IDLE:
                raise
            return await self._harness.send(external_input, mode=DeliveryMode.AUTO)

    def delivery_mode(self, *, immediate: bool) -> DeliveryMode:
        """Pick the delivery mode the provider can honor for ``immediate``."""
        if self._harness.state is not HarnessState.RUNNING:
            return DeliveryMode.AUTO
        if immediate and self._harness.card.supports(HarnessCapability.STEER):
            return DeliveryMode.STEER
        return DeliveryMode.FOLLOW_UP

    async def abort(self, *, immediate: bool = False) -> None:
        capability = HarnessCapability.FORCE_ABORT if immediate else HarnessCapability.GRACEFUL_ABORT
        fallback = HarnessCapability.GRACEFUL_ABORT if immediate else HarnessCapability.FORCE_ABORT
        if self._harness.card.supports(capability):
            mode = AbortMode.FORCE if immediate else AbortMode.GRACEFUL
            await self._harness.abort(mode=mode)
            return
        if self._harness.card.supports(fallback):
            mode = AbortMode.GRACEFUL if immediate else AbortMode.FORCE
            await self._harness.abort(mode=mode)
            return
        if self._harness.state is not HarnessState.RUNNING:
            return
        if immediate and self._stop_on_unsupported_force_abort:
            await self.stop()
            return
        raise UnsupportedHarnessCapabilityError(
            f"harness {self._harness.card.name!r} does not support {capability.value}"
        )

    async def pause(self) -> None:
        if self._harness.state is not HarnessState.RUNNING:
            return
        if not self._harness.card.supports(HarnessCapability.PAUSE_RESUME):
            raise UnsupportedHarnessCapabilityError(
                f"harness {self._harness.card.name!r} does not support pause/resume"
            )
        await self._harness.pause()

    async def resume(self, *, query: Any | None = None) -> None:
        if self._harness.state is not HarnessState.PAUSED and query is None:
            return
        if not self._harness.card.supports(HarnessCapability.PAUSE_RESUME):
            raise UnsupportedHarnessCapabilityError(
                f"harness {self._harness.card.name!r} does not support pause/resume"
            )
        external_query = None if query is None else to_harness_input(query)
        await self._harness.resume(query=external_query)

    async def set_model(self, selection: ModelSelection) -> None:
        """Switch the underlying harness model, effort, or endpoint when supported."""
        if (
            not self._harness.card.supports(HarnessCapability.MODEL_SELECTION)
            or not isinstance(self._harness, HarnessModelControl)
        ):
            raise UnsupportedHarnessCapabilityError(
                f"harness {self._harness.card.name!r} does not support model selection"
            )
        await self._harness.set_model(selection)

    async def sync_mcp_servers(
        self,
        servers: tuple[McpServerConfig, ...] | list[McpServerConfig],
    ) -> None:
        """Refresh the underlying harness MCP server set when supported."""
        if (
            not self._harness.card.supports(HarnessCapability.DYNAMIC_MCP)
            or not isinstance(self._harness, HarnessMcpControl)
        ):
            raise UnsupportedHarnessCapabilityError(
                f"harness {self._harness.card.name!r} does not support dynamic MCP sync"
            )
        await self._harness.sync_mcp_servers(tuple(servers))

    # ------------------------------------------------------------------
    # HarnessInteractionHandler
    # ------------------------------------------------------------------

    async def handle(self, request: HarnessInteractionRequest) -> HarnessInteractionResponse:
        if (
            isinstance(request, ToolApprovalRequest)
            and self._auto_approve_tools
            and "interrupt_id" not in request.provider_data
        ):
            return ToolApprovalResponse(request_id=request.request_id, decision=ToolApprovalDecision.ALLOW)
        if isinstance(request, McpElicitationRequest):
            return McpElicitationResponse(request_id=request.request_id, status=InteractionResponseStatus.DECLINED)
        if isinstance(request, DynamicToolCallRequest):
            gateway = self._tool_gateway
            if gateway is None:
                return DynamicToolCallResponse(
                    request_id=request.request_id,
                    status=InteractionResponseStatus.DECLINED,
                    is_error=True,
                    error_message="no native tool gateway is available",
                )
            try:
                result = await gateway.invoke(
                    ToolInvocation(
                        call_id=request.call_id,
                        name=request.tool_name,
                        arguments=request.arguments,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - surface host tool failures to the provider
                logger.exception("native tool %s failed", request.tool_name)
                return DynamicToolCallResponse(
                    request_id=request.request_id,
                    status=InteractionResponseStatus.COMPLETED,
                    is_error=True,
                    error_message=str(exc) or type(exc).__name__,
                )
            return DynamicToolCallResponse(
                request_id=request.request_id,
                status=InteractionResponseStatus.COMPLETED,
                result=result.content,
                is_error=result.is_error,
            )
        if isinstance(request, ProviderInteractionRequest):
            handler = self._provider_interaction_handler
            if handler is None:
                return ProviderInteractionResponse(
                    request_id=request.request_id,
                    status=InteractionResponseStatus.DECLINED,
                )
            return await handler(request)
        if request.request_id in self._pending:
            raise HarnessStateError(f"interaction {request.request_id!r} is already pending")
        loop = asyncio.get_running_loop()
        pending = _PendingInteraction(request=request, future=loop.create_future())
        self._pending[request.request_id] = pending
        await self._output_queue.put(self._interaction_chunk(request))
        try:
            return await pending.future
        finally:
            self._pending.pop(request.request_id, None)

    async def cancel(
        self,
        request_id: str,
        *,
        reason: InteractionCancelReason = InteractionCancelReason.PROVIDER_WITHDREW,
    ) -> None:
        pending = self._pending.pop(request_id, None)
        if pending is None or pending.future.done():
            return
        pending.future.set_result(_cancelled_response(pending.request))
        logger.debug("harness interaction %s cancelled: %s", request_id, reason.value)

    def _fail_pending(self, reason: InteractionCancelReason) -> None:
        for request_id in list(self._pending):
            pending = self._pending.pop(request_id)
            if not pending.future.done():
                pending.future.set_result(_cancelled_response(pending.request))
        logger.debug("harness pending interactions released: %s", reason.value)

    def _resolve_pending(self, user_input: InteractiveInput) -> bool:
        """Answer pending interactions from ``user_input``; ``True`` when any matched."""
        answered = False
        if user_input.raw_inputs is not None and len(self._pending) == 1:
            request_id = next(iter(self._pending))
            answered = self._answer(request_id, user_input.raw_inputs)
        for request_id, value in self._matched_answers(user_input).items():
            answered = self._answer(request_id, value) or answered
        return answered

    def _answer(self, request_id: str, value: Any) -> bool:
        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            return False
        pending.future.set_result(_response_for(pending.request, value))
        return True

    # ------------------------------------------------------------------
    # Event projection
    # ------------------------------------------------------------------

    async def _pump_events(self, cursor: Any) -> None:
        try:
            async for envelope in cursor:
                observer = self._event_observer
                if observer is not None:
                    await observer(envelope)
                payload = envelope.event
                if isinstance(payload, TurnLifecycleEvent) and payload.kind is TurnEventKind.STARTED:
                    self._output_text.clear()
                    self._answer_segment.clear()
                    self._turn_streamed_answer = False
                if isinstance(payload, OutputEvent):
                    chunk = self._project_output(payload)
                elif isinstance(payload, UsageUpdatedEvent):
                    chunk = self._project_usage(envelope, payload)
                elif isinstance(payload, ItemLifecycleEvent) and payload.item_type == FILE_ITEM:
                    chunk = await self._project_file(envelope.item_id, payload)
                elif isinstance(payload, ItemLifecycleEvent):
                    chunk = self._project_item(envelope.item_id, payload)
                elif isinstance(payload, TurnLifecycleEvent) and self._emit_turn_lifecycle:
                    chunk = self._project_turn_lifecycle(envelope.turn_id, payload)
                elif isinstance(payload, TurnLifecycleEvent):
                    chunk = self._project_turn_terminal(envelope.turn_id, payload)
                else:
                    chunk = None
                if chunk is not None:
                    await self._output_queue.put(chunk)
                if isinstance(payload, TurnLifecycleEvent) and payload.kind in TERMINAL_TURN_EVENT_KINDS:
                    key = (envelope.provider_session_id or self.session_id or "", envelope.turn_id or "")
                    self._usage_totals.pop(key, None)
                    self._usage_sequences.pop(key, None)
        finally:
            await cursor.aclose()

    def _project_usage(self, envelope: HarnessEvent, event: UsageUpdatedEvent) -> OutputSchema | None:
        """Project turn usage counters without mixing billing usage with context occupancy."""
        key = (envelope.provider_session_id or self.session_id or "", envelope.turn_id or "")
        if envelope.sequence <= self._usage_sequences.get(key, -1):
            return None
        self._usage_sequences[key] = envelope.sequence
        totals = self._usage_totals.setdefault(key, {})
        for name in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "reasoning_output_tokens",
            "total_tokens",
        ):
            value = getattr(event.usage, name)
            if value is not None:
                totals[name] = (
                    totals.get(name, 0) + value
                    if event.mode is UsageUpdateMode.DELTA
                    else value
                )
        if event.usage.total_tokens is None and "input_tokens" in totals and "output_tokens" in totals:
            totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
        usage = dict(totals)
        if "cached_input_tokens" in usage:
            usage["cache_tokens"] = usage["cached_input_tokens"]
        return OutputSchema(
            type="harness.usage",
            index=self._next_output_index(),
            payload={
                "usage": usage,
                "turn_id": envelope.turn_id or "",
                "provider_session_id": key[0],
                "model": str(event.usage.provider_data.get("model_name") or "")[:256],
            },
        )

    def _project_turn_terminal(self, turn_id: str | None, event: TurnLifecycleEvent) -> OutputSchema | None:
        """Project a terminal turn the host asked to hear about; None otherwise."""
        if self._emit_turn_failure and event.kind is TurnEventKind.FAILED:
            return self._project_turn_failure(turn_id, event)
        if self._emit_turn_answer and event.kind is TurnEventKind.FINISHED:
            return self._project_turn_answer(event)
        return None

    def _project_turn_answer(self, event: TurnLifecycleEvent) -> OutputSchema | None:
        """Project a finished turn's closing reply as a DeepAgent ``answer`` chunk.

        The answer is the reply segment the turn streamed since its last tool
        call, not the provider's ``final_output`` alone: a consumer replaces the
        segment's accumulated deltas with the answer, and a turn that answered a
        steered message in a cycle of its own streamed more than its last
        message. ``final_output`` stands in only when the turn streamed no
        answer text at all: after a tool call that nothing followed it is no
        new reply -- a provider reports the text it last saw there, which the
        host already showed before the call -- so the turn closes without one.
        """
        text = "".join(self._answer_segment)
        if not text and not self._turn_streamed_answer:
            final_output = event.result.final_output if event.result is not None else None
            text = final_output if isinstance(final_output, str) else ""
        if not text:
            return None
        return OutputSchema(
            type="answer",
            index=self._next_output_index(),
            payload={"output": text, "result_type": "answer"},
        )

    def _project_turn_failure(self, turn_id: str | None, event: TurnLifecycleEvent) -> OutputSchema | None:
        """Project a failed turn as a DeepAgent ``task_failed`` frame; None for any other turn event."""
        if event.kind is not TurnEventKind.FAILED:
            return None
        error = event.result.error if event.result is not None else None
        message = error.message if error is not None else ""
        text = message or f"{self._harness.card.name} turn failed"
        return ControllerOutputChunk(
            index=self._next_output_index(),
            payload=ControllerOutputPayload(
                type=EventType.TASK_FAILED,
                data=[TextDataFrame(text=text)],
                metadata={"turn_id": turn_id or ""},
            ),
            last_chunk=True,
        )

    def _project_turn_lifecycle(self, turn_id: str | None, event: TurnLifecycleEvent) -> OutputSchema | None:
        if event.kind is not TurnEventKind.STARTED and event.kind not in TERMINAL_TURN_EVENT_KINDS:
            return None
        payload: dict[str, Any] = {"turn_id": turn_id or "", "kind": event.kind.value}
        result = event.result
        if result is not None:
            if result.error is not None:
                payload["error_message"] = result.error.message
                payload["error_code"] = result.error.code
            if result.termination is not None:
                payload["termination_kind"] = result.termination.kind.value
            if isinstance(result.final_output, str):
                payload["final_output"] = result.final_output
        return OutputSchema(type=TURN_LIFECYCLE, index=self._next_output_index(), payload=payload)

    def _project_output(self, output: OutputEvent) -> OutputSchema | None:
        value = json_value_to_builtin(output.content)
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        previous = self._output_text.get(output.output_id, "")
        if output.channel is OutputChannel.SYSTEM:
            content = previous + text if output.operation is OutputOperation.DELTA else text
            self._output_text[output.output_id] = content
            if not content or content == previous:
                return None
            return OutputSchema(
                type="harness.notice",
                index=self._next_output_index(),
                payload={"content": content, "notice_id": output.output_id},
            )
        if output.operation is OutputOperation.DELTA:
            emitted = text
            self._output_text[output.output_id] = previous + text
        elif not previous:
            emitted = text
            self._output_text[output.output_id] = text
        elif text.startswith(previous):
            emitted = text[len(previous):]  # fmt: skip
            self._output_text[output.output_id] = text
        else:
            # OutputSchema has append-only semantics.  The protocol event stays
            # authoritative; avoid duplicating a FINAL snapshot after its deltas.
            return None
        if not emitted:
            return None
        if output.channel is OutputChannel.ANSWER:
            self._answer_segment.append(emitted)
            self._turn_streamed_answer = True
        chunk_type = "llm_reasoning" if output.channel is OutputChannel.REASONING else "llm_output"
        return OutputSchema(
            type=chunk_type,
            index=self._next_output_index(),
            payload={
                "content": emitted,
                "result_type": "answer",
                "output_id": output.output_id,
                "operation": output.operation.value,
            },
        )

    def _project_item(self, item_id: str | None, item: ItemLifecycleEvent) -> OutputSchema | None:
        if item.item_type in (TODO_ITEM, SUBAGENT_ITEM, REFERENCE_ITEM):
            return self._project_panel_item(item)
        if item.item_type != "tool":
            return None
        # A tool call closes the reply segment before it, as it does in a host
        # that turns the call into a bubble boundary.
        self._answer_segment.clear()
        data = json_value_to_builtin(item.data)
        if not isinstance(data, dict):
            return None
        if item.kind is ItemEventKind.STARTED:
            arguments = data.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
            return OutputSchema(
                type="tool_call",
                index=self._next_output_index(),
                payload={
                    "name": data.get("name") or data.get("tool_name") or "unknown",
                    "arguments": arguments,
                    "tool_call_id": item_id or "",
                },
            )
        if item.kind is ItemEventKind.COMPLETED:
            payload = {
                "tool_name": data.get("tool_name") or data.get("name") or "unknown",
                "result": data.get("result"),
                "tool_call_id": item_id or "",
            }
            # Independent model-facing text next to the structured ``result``;
            # providers that do not render tool results simply omit it.
            rendered_result = data.get("rendered_result")
            if isinstance(rendered_result, str):
                payload["rendered_result"] = rendered_result
            return OutputSchema(
                type="tool_result",
                index=self._next_output_index(),
                payload=payload,
            )
        return None

    def _project_panel_item(self, item: ItemLifecycleEvent) -> OutputSchema | None:
        """Project a ``todo``, ``reference``, or ``subagent`` item into an ``OutputSchema`` chunk."""
        data = json_value_to_builtin(item.data)
        projected: tuple[str, dict[str, Any]] | None = None
        if isinstance(data, dict) and item.item_type == TODO_ITEM:
            todos = todo_payload(data)
            projected = None if todos is None else (TODO_UPDATED, todos)
        elif isinstance(data, dict) and item.item_type == REFERENCE_ITEM:
            references = reference_payload(data)
            projected = None if references is None else (REFERENCES_UPDATED, references)
        elif isinstance(data, dict):
            projected = subagent_chunk(data, parent_session_id=self._host_session_id)
        if projected is None:
            logger.debug("harness %s item dropped: unexpected data", item.item_type)
            return None
        chunk_type, payload = projected
        return OutputSchema(type=chunk_type, index=self._next_output_index(), payload=payload)

    async def _project_file(
        self,
        item_id: str | None,
        item: ItemLifecycleEvent,
    ) -> OutputSchema | None:
        """Project a completed ``file`` item only when it resolves inside the working directory."""
        if item.kind is not ItemEventKind.COMPLETED:
            return None
        data = json_value_to_builtin(item.data)
        payload = (
            await asyncio.to_thread(file_payload, data, cwd=self._cwd)
            if isinstance(data, dict)
            else None
        )
        if payload is None:
            logger.warning(
                "harness file item %s dropped: not a file inside the working directory",
                item_id or "",
            )
            return OutputSchema(
                type="harness.notice",
                index=self._next_output_index(),
                payload={
                    "notice_id": f"file-refused:{item_id or self._output_index}",
                    "content": (
                        "File delivery refused (FILE_WORKSPACE_REFUSED): "
                        "path is outside the working directory or unreadable."
                    ),
                },
            )
        payload["item_id"] = item_id or ""
        return OutputSchema(type=FILE_DELIVERED, index=self._next_output_index(), payload=payload)

    def _interaction_chunk(self, request: HarnessInteractionRequest) -> OutputSchema:
        if isinstance(request, UserInputRequest):
            value: dict[str, Any] = {
                "kind": "user_input",
                "interrupt_id": request.request_id,
                "prompt": request.prompt,
                "choices": list(request.choices),
                "provider_data": json_value_to_builtin(request.provider_data),
            }
        else:
            approval = request  # ToolApprovalRequest
            value = {
                "kind": "tool_approval",
                "interrupt_id": request.request_id,
                "tool_name": approval.tool_name,
                "arguments": json_value_to_builtin(approval.arguments),
                "reason": approval.reason,
                "provider_data": json_value_to_builtin(approval.provider_data),
            }
        return OutputSchema(
            type=INTERACTION,
            index=self._next_output_index(),
            payload=InteractionOutput(id=request.request_id, value=value),
        )

    def _next_output_index(self) -> int:
        index = self._output_index
        self._output_index += 1
        return index


def to_harness_input(content: Any) -> HarnessInput:
    """Wrap DeepAgent-style content as a protocol input."""
    if isinstance(content, HarnessInput):
        return content
    if isinstance(content, (str, int, float, bool, list, tuple, dict)) or content is None:
        return HarnessInput(content=content)
    return HarnessInput(content=str(content))


def _response_for(request: HarnessInteractionRequest, value: Any) -> HarnessInteractionResponse:
    if isinstance(request, ToolApprovalRequest):
        answer = _approval_answer(value)
        provider_data: dict[str, Any] = {}
        if "action" in answer:  # a skill evolution approval
            approved = answer["action"] in ("allow_once", "allow_always")
            remember = answer["action"] == "allow_always"
        else:
            # Editing the arguments approves the edited call, as it always did.
            if "approved" in answer:
                approved = _flag_is_true(answer.get("approved"))
            else:
                approved = "updated_arguments" in answer
            remember = _flag_is_true(answer.get("auto_confirm"))
            persist_allow = answer.get("persist_allow")
            # Omitted persist_allow still means permanent; explicit form strings
            # like "false"/"no" must not be treated as permanent allow.
            if remember and (persist_allow is None or _flag_is_true(persist_allow)):
                provider_data["persist_allow"] = True
        if not approved:
            decision = ToolApprovalDecision.DENY
        elif remember:
            decision = ToolApprovalDecision.ALLOW_FOR_SESSION
        else:
            decision = ToolApprovalDecision.ALLOW
        updated = answer.get("updated_arguments")
        feedback = answer.get("feedback")
        return ToolApprovalResponse(
            request_id=request.request_id,
            decision=decision,
            updated_arguments=updated if isinstance(updated, dict) else None,
            reason=str(feedback) if feedback else None,
            provider_data=provider_data,
        )
    return UserInputResponse(
        request_id=request.request_id,
        status=InteractionResponseStatus.COMPLETED,
        content=_json_ready(value),
    )


def _flag_is_true(value: Any) -> bool:
    """True only for boolean ``True`` or an approval word (``yes``, ``true``, …).

    A dict answer may carry ``approved`` / ``auto_confirm`` /
    ``persist_allow`` as form strings (``"false"``, ``"no"``).
    ``bool("false")`` is True, so those must be parsed with the same word
    list as a bare-text answer; any other type is a denial.
    """
    if value is True:
        return True
    if isinstance(value, str):
        return interrupt_answer(InterruptKind.CONFIRM, text=value).get("approved") is True
    return False


def _approval_answer(value: Any) -> dict[str, Any]:
    """An approval answer as a dict: a typed word is read like ``interrupt_answer`` reads it."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        return interrupt_answer(InterruptKind.CONFIRM, text=value)
    # A bool decides; any other value (None, numbers, lists) denies.
    return {"approved": value is True}


def _cancelled_response(request: HarnessInteractionRequest) -> HarnessInteractionResponse:
    if isinstance(request, ToolApprovalRequest):
        return ToolApprovalResponse(
            request_id=request.request_id,
            decision=ToolApprovalDecision.DENY,
            reason="interaction cancelled",
        )
    return UserInputResponse(request_id=request.request_id, status=InteractionResponseStatus.CANCELLED)


def _json_ready(value: Any) -> Any:
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return value


__all__ = [
    "EventObserver",
    "HarnessIOAdapter",
    "INTERACTIVE_INPUT_KIND",
    "ProviderInteractionHandler",
    "TURN_LIFECYCLE",
    "to_harness_input",
]
