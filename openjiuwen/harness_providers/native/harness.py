# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""HarnessProtocol implementation over the in-process DeepAgent interaction loop."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Awaitable, Callable, Mapping, cast

from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.foundation.tool import ClientToolResult, ClientToolStatus
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.core.single_agent.ability_manager import resolve_tool_result_text
from openjiuwen.core.single_agent.interrupt.answers import (
    APPROVAL_CHOICES,
    interrupt_answer,
    is_approval_kind,
)
from openjiuwen.core.single_agent.interrupt.response import (
    InterruptKind,
    ToolCallInterruptRequest,
    interrupt_kind_of,
)
from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentRail, ToolCallInputs
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.build_context import BuildContext
from openjiuwen.harness.schema.extension_spec import AgentTemplateSpec
from openjiuwen.harness.schema.interaction import InputDispatchMode, SendInputRequest
from openjiuwen.harness.stream_restart import LLM_STREAM_RESTART, AnswerStart
from openjiuwen.harness_protocol import (
    PROTOCOL_VERSION,
    AbortMode,
    ContentBlock,
    DynamicToolCallRequest,
    DynamicToolCallResponse,
    HarnessCapability,
    HarnessCard,
    HarnessContext,
    HarnessInput,
    HarnessProtocolError,
    HostCapability,
    InteractionResponseStatus,
    ItemEventKind,
    ItemLifecycleEvent,
    MessageRole,
    OutputChannel,
    OutputEvent,
    OutputKind,
    OutputOperation,
    ProviderEvent,
    ResumePolicy,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApprovalResponse,
    TurnError,
    TurnEventKind,
    TurnMessage,
    TurnResult,
    TurnStatus,
    UnsupportedHarnessCapabilityError,
    UserInputRequest,
    UserInputResponse,
    freeze_json_object,
    freeze_json_value,
    json_value_to_builtin,
)
from openjiuwen.harness_providers.base import (
    PendingTurn,
    ProviderStartupError,
    SerializedTurnHarness,
    TurnTiming,
    interrupted_result,
    logger,
)
from openjiuwen.harness_providers.inputs import harness_input_text
from openjiuwen.harness_providers.jsonsafe import to_json_object, to_json_safe
from openjiuwen.harness_providers.native.model_stream import (
    INTERRUPTED_STATUS,
    ModelStreamItems,
    stream_event_from_payload,
)

ADAPTER_VERSION = "0.1.0"
PROVIDER_NAME = "deepagent"
INTERACTIVE_INPUT_METADATA_KIND = "interactive_input"
# The provider event a restarted model answer is announced with (the agent's frame name).
STREAM_RESTART_EVENT_TYPE = LLM_STREAM_RESTART
_CONTEXT_PROMPT_SECTION = "harness_context"
_TOOL_CALL_CHUNK = "tool_call"
_TOOL_RESULT_CHUNK = "tool_result"
_STREAM_EVENT_CHUNK = "llm_stream_event"

AgentFactory = Callable[[HarnessContext], "DeepAgent | Awaitable[DeepAgent]"]


class _ObservationRail(AgentRail):
    """Mirror tool execution onto the session stream as ``tool_call`` chunks.

    DeepAgent streams model text but not tool activity; this rail adds the
    tool lifecycle so the harness can emit ``ItemLifecycleEvent`` for it.
    """

    priority = 5

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        session = ctx.session
        inputs = ctx.inputs
        if session is None or not isinstance(inputs, ToolCallInputs):
            return
        await session.write_stream(
            OutputSchema(
                type=_TOOL_CALL_CHUNK,
                index=0,
                payload={
                    "tool_call_id": _tool_call_id(inputs),
                    "tool_name": inputs.tool_name,
                    "tool_args": _parse_args(inputs.tool_args),
                },
            )
        )

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        session = ctx.session
        inputs = ctx.inputs
        if session is None or not isinstance(inputs, ToolCallInputs):
            return
        payload: dict[str, Any] = {
            "tool_call_id": _tool_call_id(inputs),
            "tool_name": inputs.tool_name,
            "tool_result": to_json_safe(inputs.tool_result),
        }
        # ``tool_result`` keeps the structured value; ``rendered_result`` is the
        # separate model-facing text, so structure parsers stay unaffected.
        rendered_result = resolve_tool_result_text(inputs, ctx.exception)
        if rendered_result is not None:
            payload["rendered_result"] = rendered_result
        await session.write_stream(
            OutputSchema(
                type=_TOOL_RESULT_CHUNK,
                index=0,
                payload=payload,
            )
        )


class _TurnState:
    """Chunk accumulation for one external turn."""

    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        self.answer_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        # Drops the text of a model answer that restarts from the two lists above.
        self.answer_start = AnswerStart()
        self.final_output: str | None = None
        self.result_type: str | None = None
        self.error: TurnError | None = None
        self.pending_interrupts: dict[str, Any] = {}
        self.tool_blocks: list[ContentBlock] = []
        self.tool_messages: list[TurnMessage] = []
        self.emitted_output = False
        # Item events for model stream updates; set only when the host declared MODEL_STREAM_OBSERVATION.
        self.model_stream: ModelStreamItems | None = None

    def messages(self) -> tuple[TurnMessage, ...]:
        blocks: list[ContentBlock] = []
        if self.reasoning_parts:
            blocks.append(
                ContentBlock(
                    block_id=f"{self.turn_id}:reasoning",
                    kind="reasoning",
                    content="".join(self.reasoning_parts),
                )
            )
        if self.answer_parts:
            blocks.append(
                ContentBlock(
                    block_id=f"{self.turn_id}:text",
                    kind="text",
                    content="".join(self.answer_parts),
                )
            )
        blocks.extend(self.tool_blocks)
        assistant = TurnMessage(
            message_id=f"{self.turn_id}:assistant",
            role=MessageRole.ASSISTANT,
            content=tuple(blocks),
        )
        return (assistant, *self.tool_messages)


class DeepAgentHarness(SerializedTurnHarness):
    """Adapt one DeepAgent's session-scoped interaction loop to protocol v1.

    One external Turn is one attached output stream: the input is dispatched
    through ``send_input`` and the turn ends when DeepAgent finishes the
    stream (its own task-loop continuations stay inside the turn).  An
    interrupt keeps the turn open and is resolved through a host interaction
    before the round resumes (``request_id`` = the interrupt id):

    - approval kinds (permission, confirm, team tool and skill evolution
      approvals) become ``ToolApprovalRequest`` when the host declared
      ``TOOL_APPROVAL`` (and the card lists it), otherwise a
      ``UserInputRequest`` offering allow / allow_always / deny; editing
      arguments on approval is not supported (``updated_arguments`` denies
      the call), ``ABORT`` or ``interrupt=True`` stops the turn, and
      ``ALLOW_FOR_SESSION`` with ``provider_data["persist_allow"] is True``
      allows permanently;
    - ``client_tool`` becomes ``DynamicToolCallRequest`` when the host declared
      ``DYNAMIC_TOOL_CALL``; otherwise the call ends with a tool error saying
      the host cannot run client tools;
    - every other kind (``ask_user``, undeclared kinds and kinds of other
      rails) becomes ``UserInputRequest`` and is answered with the host's
      content as is;
    - a workflow interaction is no interrupt request: it becomes
      ``UserInputRequest`` with ``request_id`` = its own id and empty
      ``interrupt_id`` and ``kind``, and is answered by that id.

    Requests carry ``kind``, ``interrupt_id`` and ``tool_call_id`` in
    ``provider_data``. Approvals and questions go to every host with an
    interaction handler, whatever capabilities it declared; without a
    handler the turn stays paused. Client calls are asked last, so a host
    that stops the turn never discards a client result.

    When the host declares ``MODEL_STREAM_OBSERVATION`` the agent's
    ``stream_model_events`` is switched on and each output item the model
    writes becomes an item event sequence (see ``model_stream``; only a model in
    Responses mode streams such updates, other APIs give none); every item
    started is completed, by its own end, the stream's closing update, a
    restart or the end of the turn. A restarted model answer (the agent's
    ``llm_stream_restart`` frame, sent whatever the host declared) reaches every
    host as a ``STREAM_RESTART_EVENT_TYPE`` provider event; with the capability
    the items it left open are completed and the output blocks it changed are
    restated as snapshots first.
    """

    card = HarnessCard(
        name=PROVIDER_NAME,
        implementation_version=ADAPTER_VERSION,
        protocol_version=PROTOCOL_VERSION,
        compatible_protocol_versions=frozenset({PROTOCOL_VERSION}),
        capabilities=frozenset({HarnessCapability.STEER, HarnessCapability.FORCE_ABORT}),
        optional_host_capabilities=frozenset({
            HostCapability.USER_INPUT,
            HostCapability.TOOL_APPROVAL,
            HostCapability.DYNAMIC_TOOL_CALL,
            HostCapability.MODEL_STREAM_OBSERVATION,
        }),
    )

    def __init__(
        self,
        agent_factory: AgentFactory,
        *,
        agent_template: AgentTemplateSpec | None = None,
        session_id: str | None = None,
        language: str | None = None,
        event_buffer_capacity: int = 1024,
    ) -> None:
        """Bind the agent construction recipe; the agent is built on ``start``.

        Args:
            agent_factory: Builds the (unstarted) ``DeepAgent`` for a context.
            agent_template: Optional manifest template hot-loaded onto the agent
                before the first turn (prompt sections, tools, rails, skills,
                sub-agents).
            session_id: Explicit DeepAgent session id; defaults to the host
                session id joined with the agent id.
            language: Language used when resolving the template.
            event_buffer_capacity: Bounded observation buffer capacity.
        """
        super().__init__(event_buffer_capacity=event_buffer_capacity)
        self._agent_factory = agent_factory
        self._agent_template = agent_template
        self._session_id_override = session_id
        self._language = language
        self._agent: DeepAgent | None = None
        self._agent_session: Any = None

    @property
    def agent(self) -> DeepAgent | None:
        """Return the live DeepAgent of the active cycle."""
        return self._agent

    # ------------------------------------------------------------------
    # Provider hooks
    # ------------------------------------------------------------------

    def _validate_context(self, context: HarnessContext) -> None:
        super()._validate_context(context)
        if context.resume_policy is ResumePolicy.REQUIRE_RESUME or context.checkpoint is not None:
            raise UnsupportedHarnessCapabilityError("the DeepAgent harness does not restore protocol checkpoints")
        if context.mcp_servers:
            raise UnsupportedHarnessCapabilityError(
                "declare MCP servers in the agent manifest; the DeepAgent harness does not mount context MCP servers"
            )

    async def _open_session(self, context: HarnessContext) -> str | None:
        from openjiuwen.core.session.agent import create_agent_session

        try:
            agent = self._agent_factory(context)
            if asyncio.iscoroutine(agent) or isinstance(agent, Awaitable):
                agent = await agent
            if not isinstance(agent, DeepAgent):
                raise TypeError("agent_factory must return a DeepAgent")
            agent.add_rail(_ObservationRail())
            if context.system_prompt:
                _append_context_prompt(agent, context.system_prompt, self._language)
            # The interaction loop never initializes the agent on its own: the
            # pending rails (including the observation rail) must be registered
            # and the cwd ContextVar seeded here, before the supervisor and the
            # task scheduler tasks are spawned and inherit this context.
            await agent.ensure_initialized()
            session_id = self._session_id_override or f"{context.host_session_id}:{context.agent_id}"
            session = create_agent_session(session_id=session_id, card=agent.card)
            await session.pre_run(inputs={})
            await agent.start(session=session)
            if self._agent_template is not None:
                build_context = BuildContext(
                    language=self._language or "cn",
                    workspace=agent.deep_config.workspace if agent.deep_config is not None else None,
                    member_card_id=agent.card.id,
                )
                await agent.load_agent_template_spec(self._agent_template, context=build_context)
            if self._host_declares(HostCapability.MODEL_STREAM_OBSERVATION):
                enable_model_stream_events(agent)
        except Exception as exc:
            raise ProviderStartupError(
                f"DeepAgent harness startup failed: {type(exc).__name__}",
                error=TurnError(message=str(exc) or type(exc).__name__, code=type(exc).__name__, category="sdk_error"),
            ) from exc
        self._agent = agent
        self._agent_session = session
        return session_id

    async def _close_session(self) -> None:
        agent = self._agent
        session = self._agent_session
        self._agent = None
        self._agent_session = None
        if agent is not None:
            try:
                await agent.stop()
            except Exception:
                logger.exception("[deepagent] stop failed during teardown")
        if session is not None:
            try:
                await session.post_run()
            except Exception:
                logger.exception("[deepagent] session post_run failed during teardown")

    async def _execute_turn(self, turn: PendingTurn) -> tuple[TurnEventKind, TurnResult]:
        timing = TurnTiming()
        state = _TurnState(turn.turn_id)
        if self._host_declares(HostCapability.MODEL_STREAM_OBSERVATION):
            state.model_stream = ModelStreamItems()
        agent = self._agent
        if agent is None:
            raise HarnessProtocolError("DeepAgent disappeared during an active cycle")
        query: Any = _turn_query(turn.content)
        try:
            while True:
                await self._run_round(agent, turn, state, query)
                if turn.abort_requested or not state.pending_interrupts or state.error is not None:
                    break
                resume_input = await self._resolve_interrupts(turn, state)
                if resume_input is None:
                    break
                state.pending_interrupts.clear()
                query = resume_input
        except Exception as exc:
            if not turn.abort_requested:
                logger.exception("[deepagent] turn %s failed", turn.turn_id)
                state.error = TurnError(
                    message=f"DeepAgent turn failed: {exc}",
                    code=type(exc).__name__,
                    category="sdk_error",
                )
        await self._close_model_items(turn, state, reason="aborted" if turn.abort_requested else "turn_ended")
        return self._build_result(turn, state, timing)

    async def _close_model_items(self, turn: PendingTurn, state: _TurnState, *, reason: str) -> None:
        """Complete the model items no closing update ended (a cancelled stream, a lost frame)."""
        if state.model_stream is None:
            return
        try:
            for event, item_id in state.model_stream.close_all(INTERRUPTED_STATUS, reason=reason):
                await self._emit(event, turn=turn, item_id=item_id)
        except Exception:
            logger.exception("[deepagent] closing model items of turn %s failed", turn.turn_id)

    async def _run_round(self, agent: DeepAgent, turn: PendingTurn, state: _TurnState, query: Any) -> None:
        stream = await agent.attach_output()
        if stream is None:
            raise HarnessProtocolError("DeepAgent output stream already has a consumer")
        try:
            await agent.send_input(SendInputRequest(request_id=turn.turn_id, inputs={"query": query}))
            async for chunk in stream:
                await self._consume_chunk(turn, state, chunk)
        finally:
            await stream.close(abort_active_round=turn.abort_requested)

    async def _consume_chunk(self, turn: PendingTurn, state: _TurnState, chunk: Any) -> None:
        chunk_type = getattr(chunk, "type", None)
        payload = getattr(chunk, "payload", None)
        if isinstance(chunk, Mapping):
            chunk_type = chunk.get("type", chunk_type)
            payload = chunk.get("payload", payload)
        if chunk_type == STREAM_RESTART_EVENT_TYPE:
            await self._restart_model_answer(turn, state, payload)
            return
        state.answer_start.see(chunk_type, state.answer_parts, state.reasoning_parts)
        if chunk_type == "llm_output":
            text = _payload_text(payload)
            if text:
                state.answer_parts.append(text)
                state.emitted_output = True
                await self._emit(_delta(turn.turn_id, OutputChannel.ANSWER, text), turn=turn)
            return
        if chunk_type == "llm_reasoning":
            text = _payload_text(payload)
            if text:
                state.reasoning_parts.append(text)
                await self._emit(_delta(turn.turn_id, OutputChannel.REASONING, text), turn=turn)
            return
        if chunk_type == _STREAM_EVENT_CHUNK:
            # Updates reach a host only when it asked; otherwise they are dropped, as before they existed.
            stream = state.model_stream
            event = stream_event_from_payload(payload) if stream is not None else None
            if stream is not None and event is not None:
                for item_event, item_id in stream.update(event):
                    await self._emit(item_event, turn=turn, item_id=item_id)
            return
        if chunk_type == _TOOL_CALL_CHUNK and isinstance(payload, Mapping):
            call_id = str(payload.get("tool_call_id") or uuid.uuid4().hex)
            if state.model_stream is not None:
                state.model_stream.reserve(call_id)
            name = str(payload.get("tool_name") or "unknown")
            arguments = to_json_safe(payload.get("tool_args"))
            state.tool_blocks.append(
                ContentBlock(
                    block_id=f"{turn.turn_id}:tool:{call_id}",
                    kind="tool_call",
                    content={"name": name, "arguments": arguments},
                    data={"call_id": call_id},
                )
            )
            await self._emit(
                ItemLifecycleEvent(
                    kind=ItemEventKind.STARTED,
                    item_type="tool",
                    data=freeze_json_object({"name": name, "arguments": arguments}),
                ),
                turn=turn,
                item_id=call_id,
            )
            return
        if chunk_type == _TOOL_RESULT_CHUNK and isinstance(payload, Mapping):
            call_id = str(payload.get("tool_call_id") or uuid.uuid4().hex)
            name = str(payload.get("tool_name") or "unknown")
            result = to_json_safe(payload.get("tool_result"))
            rendered_result = payload.get("rendered_result")
            block_data: dict[str, Any] = {"call_id": call_id}
            item_data: dict[str, Any] = {"tool_name": name, "result": result}
            if isinstance(rendered_result, str):
                block_data["rendered_result"] = rendered_result
                item_data["rendered_result"] = rendered_result
            state.tool_messages.append(
                TurnMessage(
                    message_id=f"{turn.turn_id}:tool-result:{call_id}",
                    role=MessageRole.TOOL,
                    content=(
                        ContentBlock(
                            block_id=f"{turn.turn_id}:tool-result:{call_id}",
                            kind="tool_result",
                            content=freeze_json_value(result),
                            data=block_data,
                        ),
                    ),
                )
            )
            await self._emit(
                ItemLifecycleEvent(
                    kind=ItemEventKind.COMPLETED,
                    item_type="tool",
                    data=freeze_json_object(item_data),
                ),
                turn=turn,
                item_id=call_id,
            )
            return
        if chunk_type == "answer" and isinstance(payload, Mapping):
            output = payload.get("output")
            state.final_output = output if isinstance(output, str) else json.dumps(to_json_safe(output))
            state.result_type = str(payload.get("result_type") or "answer")
            return
        if chunk_type == INTERACTION:
            interrupt_id, value = _interaction_payload(payload)
            if interrupt_id:
                state.pending_interrupts[interrupt_id] = value
            return
        if chunk_type == "execution.error" and isinstance(payload, Mapping):
            state.error = TurnError(
                message=str(payload.get("message") or "DeepAgent execution error"),
                code=str(payload.get("code") or "execution_error"),
                category="sdk_error",
            )
            return
        await self._emit(
            ProviderEvent(
                provider=PROVIDER_NAME,
                event_type=str(chunk_type or "chunk"),
                schema_version="1",
                payload=freeze_json_object(to_json_object(payload)),
            ),
            turn=turn,
        )

    async def _restart_model_answer(self, turn: PendingTurn, state: _TurnState, payload: Any) -> None:
        """The model call is asked again: drop the answer shown so far and tell the host.

        ``AnswerStart`` drops the failed attempt's text from the turn result. With
        MODEL_STREAM_OBSERVATION the items that attempt left open are completed first
        (its closing update normally did that already), and each output block whose
        text was dropped is restated as a snapshot of what is kept.
        """
        values = to_json_object(payload)
        stream = state.model_stream
        if stream is not None:
            reason = values.get("reason")
            closing = stream.close_all(INTERRUPTED_STATUS, reason=reason if isinstance(reason, str) else None)
            for item_event, item_id in closing:
                await self._emit(item_event, turn=turn, item_id=item_id)
        shown_answer, shown_reasoning = len(state.answer_parts), len(state.reasoning_parts)
        state.answer_start.see(LLM_STREAM_RESTART, state.answer_parts, state.reasoning_parts)
        if stream is not None and len(state.reasoning_parts) < shown_reasoning:
            text = "".join(state.reasoning_parts)
            await self._emit(_snapshot(turn.turn_id, OutputChannel.REASONING, text), turn=turn)
        if stream is not None and len(state.answer_parts) < shown_answer:
            text = "".join(state.answer_parts)
            await self._emit(_snapshot(turn.turn_id, OutputChannel.ANSWER, text), turn=turn)
        await self._emit(
            ProviderEvent(
                provider=PROVIDER_NAME,
                event_type=STREAM_RESTART_EVENT_TYPE,
                schema_version="1",
                payload=freeze_json_object(values),
            ),
            turn=turn,
        )

    async def _resolve_interrupts(self, turn: PendingTurn, state: _TurnState) -> InteractiveInput | None:
        """Ask the host for every pending interrupt; ``None`` leaves the turn open.

        Client calls go last: once the client ran one, the turn must resume
        with its result, so every interrupt that can stop the turn is asked
        first. ``None`` never is an answer (``InteractiveInput`` rejects it).
        """

        if not self._has_host_interactions():
            return None
        interactive_input = InteractiveInput()
        pending = sorted(state.pending_interrupts.items(), key=lambda item: _is_client_call(item[1]))
        for call_id, value in pending:
            if isinstance(value, ToolCallInterruptRequest):
                answer = await self._answer_interrupt(turn, call_id, value)
                if answer is None:
                    return None
                interactive_input.answer(value.interrupt_id, answer)
            else:
                answer = await self._request_user_input(turn, call_id, value)
                if answer is None:
                    return None
                interactive_input.update(call_id, answer)
        return interactive_input

    async def _answer_interrupt(self, turn: PendingTurn, call_id: str, request: ToolCallInterruptRequest) -> Any | None:
        kind = interrupt_kind_of(request)
        if kind == InterruptKind.CLIENT_TOOL:
            return await self._request_client_tool(turn, call_id, request)
        if kind == InterruptKind.UNDECLARED or not is_approval_kind(kind):
            # An undeclared kind keeps this harness's earlier answer: the host's content as is.
            return await self._request_user_input(turn, call_id, request)
        if self._host_declares(HostCapability.TOOL_APPROVAL):
            return await self._request_approval(turn, call_id, kind, request)
        content = await self._request_user_input(turn, call_id, request, choices=APPROVAL_CHOICES)
        if content is None or isinstance(content, dict):
            return content
        # A text-only host answers an approval with a word; anything else, nothing included, rejects.
        return interrupt_answer(kind, text=str(content))

    def _host_declares(self, capability: HostCapability) -> bool:
        return (
            capability in self.card.optional_host_capabilities
            and capability in cast(HarnessContext, self._context).host_capabilities
        )

    async def _request_user_input(
        self, turn: PendingTurn, call_id: str, value: Any, choices: tuple[str, ...] = ()
    ) -> Any | None:
        provider_data = _interrupt_provider_data(call_id, value)
        request = UserInputRequest(
            request_id=provider_data["interrupt_id"] or call_id,
            prompt=_interrupt_prompt(value),
            provider_session_id=self._session_id,
            turn_id=turn.turn_id,
            choices=choices,
            provider_data=provider_data,
        )
        response = cast(UserInputResponse, await self._request_interaction(request))
        if response.status is not InteractionResponseStatus.COMPLETED:
            return None
        # A completed response without content answers with empty text.
        content = json_value_to_builtin(response.content)
        return "" if content is None else content

    async def _request_approval(
        self, turn: PendingTurn, call_id: str, kind: str, value: ToolCallInterruptRequest
    ) -> Any | None:
        request = ToolApprovalRequest(
            request_id=value.interrupt_id,
            call_id=call_id,
            tool_name=value.tool_name,
            arguments=_tool_arguments(value.tool_args),
            provider_session_id=self._session_id,
            turn_id=turn.turn_id,
            title=value.metadata.get("ask_title") or None,
            description=value.message or None,
            reason=value.metadata.get("ask_summary") or None,
            provider_data=_interrupt_provider_data(call_id, value),
        )
        response = cast(ToolApprovalResponse, await self._request_interaction(request))
        if response.decision is ToolApprovalDecision.ABORT or response.interrupt:
            return None
        if response.decision in (ToolApprovalDecision.ALLOW, ToolApprovalDecision.ALLOW_FOR_SESSION):
            if response.updated_arguments is not None:
                # Never run the original arguments after the host edited them.
                return interrupt_answer(
                    kind,
                    approved=False,
                    feedback="The host edited the tool arguments while approving; editing arguments is not "
                    "supported, so the call was not run.",
                )
            remember = response.decision is ToolApprovalDecision.ALLOW_FOR_SESSION
            answer = interrupt_answer(kind, approved=True, remember=remember)
            if remember and response.provider_data.get("persist_allow") is True and "persist_allow" in answer:
                answer["persist_allow"] = True
            return answer
        return interrupt_answer(kind, approved=False, feedback=response.reason or "Denied by the host.")

    async def _request_client_tool(
        self, turn: PendingTurn, call_id: str, value: ToolCallInterruptRequest
    ) -> ClientToolResult:
        if not self._host_declares(HostCapability.DYNAMIC_TOOL_CALL):
            return ClientToolResult(
                status=ClientToolStatus.ERROR,
                is_error=True,
                content="This host cannot run client tools (it did not declare DYNAMIC_TOOL_CALL).",
            )
        request = DynamicToolCallRequest(
            request_id=value.interrupt_id,
            call_id=call_id,
            tool_name=value.tool_name,
            arguments=value.arguments,
            provider_session_id=self._session_id,
            turn_id=turn.turn_id,
            provider_data={
                **_interrupt_provider_data(call_id, value),
                "client_request": value.client_request,
            },
        )
        response = cast(DynamicToolCallResponse, await self._request_interaction(request))
        result = json_value_to_builtin(response.result)
        if response.is_error or response.status is InteractionResponseStatus.FAILED:
            return ClientToolResult(
                status=ClientToolStatus.ERROR,
                is_error=True,
                content=response.error_message or _result_text(result),
            )
        if response.status is not InteractionResponseStatus.COMPLETED:
            return ClientToolResult(
                status=ClientToolStatus.CANCELLED,
                content=f"The host did not run the call ({response.status.value}).",
            )
        # Text and content blocks are the result as they are; other JSON is shown as JSON and kept as data.
        if isinstance(result, (str, list)):
            return ClientToolResult(content=result)
        return ClientToolResult(content=_result_text(result), data=result)

    def _build_result(
        self,
        turn: PendingTurn,
        state: _TurnState,
        timing: TurnTiming,
    ) -> tuple[TurnEventKind, TurnResult]:
        final_output = state.final_output if state.final_output is not None else "".join(state.answer_parts)
        messages = state.messages()
        if turn.abort_requested:
            return TurnEventKind.ABORTED, interrupted_result(
                turn,
                provider_name=PROVIDER_NAME,
                timing=timing,
                messages=messages,
                final_output=final_output,
            )
        common: dict[str, Any] = {
            "messages": messages,
            "final_output": final_output,
            "started_at": timing.started_at,
            "completed_at": timing.completed_at(),
            "duration_ms": timing.duration_ms(),
        }
        if state.error is not None:
            return TurnEventKind.FAILED, TurnResult(status=TurnStatus.FAILED, error=state.error, **common)
        provider_data: dict[str, Any] = {}
        stop_reason = state.result_type or "answer"
        if state.pending_interrupts:
            stop_reason = "interrupt"
            # Tool call ids (kept under this historical key) and, per call, its interrupt.
            provider_data["pending_interrupt_ids"] = list(state.pending_interrupts)
            provider_data["pending_interrupts"] = [
                {"tool_call_id": call_id, **_interrupt_identity(value)}
                for call_id, value in state.pending_interrupts.items()
            ]
        return TurnEventKind.FINISHED, TurnResult(
            status=TurnStatus.COMPLETED,
            stop_reason=stop_reason,
            provider_data=freeze_json_object(provider_data),
            **common,
        )

    async def _steer(self, turn: PendingTurn, content: HarnessInput, *, message_id: str) -> None:
        _ = turn, message_id
        agent = self._agent
        if agent is None:
            raise HarnessProtocolError("DeepAgent disappeared during an active cycle")
        await agent.send_input(
            SendInputRequest(
                request_id=f"steer-{uuid.uuid4().hex}",
                inputs={"query": harness_input_text(content)},
                mode=InputDispatchMode.STEER,
            )
        )

    async def _interrupt_turn(self, turn: PendingTurn, mode: AbortMode) -> None:
        _ = turn, mode
        agent = self._agent
        if agent is None:
            return
        await agent.cancel_round(reason="harness_abort")


def _append_context_prompt(agent: DeepAgent, system_prompt: str, language: str | None) -> None:
    builder = agent.system_prompt_builder
    if builder is None:
        return
    builder.add_section(
        PromptSection(
            name=_CONTEXT_PROMPT_SECTION,
            content={language or "cn": system_prompt, "en": system_prompt, "cn": system_prompt},
            priority=10,
        )
    )
    agent.apply_prompt_builder_to_react_agent()


def _tool_call_id(inputs: ToolCallInputs) -> str:
    tool_call = inputs.tool_call
    call_id = getattr(tool_call, "id", None)
    if isinstance(call_id, str) and call_id:
        return call_id
    return f"{inputs.tool_name}:{inputs.react_iteration}:{uuid.uuid4().hex[:8]}"


def _parse_args(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
    return to_json_safe(value)


def _payload_text(payload: Any) -> str:
    if isinstance(payload, Mapping):
        content = payload.get("content")
        return content if isinstance(content, str) else ""
    return payload if isinstance(payload, str) else ""


def _delta(turn_id: str, channel: OutputChannel, text: str) -> OutputEvent:
    return OutputEvent(
        output_id=f"deepagent-output:{turn_id}:{channel.value}",
        kind=OutputKind.TEXT,
        content=text,
        operation=OutputOperation.DELTA,
        channel=channel,
    )


def _snapshot(turn_id: str, channel: OutputChannel, text: str) -> OutputEvent:
    """The whole text of a turn's output block, replacing the deltas sent before it."""
    return OutputEvent(
        output_id=f"deepagent-output:{turn_id}:{channel.value}",
        kind=OutputKind.TEXT,
        content=text,
        operation=OutputOperation.SNAPSHOT,
        channel=channel,
    )


def enable_model_stream_events(agent: DeepAgent) -> None:
    """Switch on the agent's typed model stream updates (``llm_stream_event`` frames).

    Sets ``DeepAgentConfig.stream_model_events``, so a later model hot reload keeps
    it, and the live inner ReAct agent's option, which it reads at each model call.
    """
    config = agent.deep_config
    if config is not None:
        config.stream_model_events = True
    react_agent = agent.react_agent
    if react_agent is not None:
        react_agent.config.stream_model_events = True


def _interaction_payload(payload: Any) -> tuple[str | None, Any]:
    if isinstance(payload, tuple) and len(payload) == 2:
        return (str(payload[0]) if payload[0] is not None else None), payload[1]
    interrupt_id = getattr(payload, "id", None)
    if isinstance(interrupt_id, str):
        return interrupt_id, getattr(payload, "value", None)
    if isinstance(payload, Mapping) and isinstance(payload.get("id"), str):
        return payload["id"], payload.get("value")
    return None, payload


def _interrupt_identity(value: Any) -> dict[str, str]:
    """``interrupt_id`` and ``kind`` of a pending value; both empty for a workflow interaction."""
    if isinstance(value, ToolCallInterruptRequest):
        return {"interrupt_id": value.interrupt_id, "kind": interrupt_kind_of(value)}
    return {"interrupt_id": "", "kind": ""}


def _is_client_call(value: Any) -> bool:
    return isinstance(value, ToolCallInterruptRequest) and interrupt_kind_of(value) == InterruptKind.CLIENT_TOOL


def _interrupt_provider_data(call_id: str, value: Any) -> dict[str, Any]:
    return {**_interrupt_identity(value), "tool_call_id": call_id, "value": to_json_safe(value)}


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False) if result is not None else ""


def _tool_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {"arguments": raw}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _interrupt_prompt(value: Any) -> str:
    """Render an ask-user interrupt value as a host-facing prompt."""

    data = to_json_safe(value)
    if isinstance(data, Mapping):
        questions = data.get("questions")
        if isinstance(questions, list):
            lines = [str(item.get("question") or "") for item in questions if isinstance(item, Mapping)]
            rendered = "\n".join(line for line in lines if line)
            if rendered:
                return rendered
        message = data.get("message")
        if isinstance(message, str) and message:
            return message
    return json.dumps(data, ensure_ascii=False) if data is not None else "The agent is waiting for your input."


def _turn_query(content: HarnessInput) -> Any:
    """Return the DeepAgent query for a protocol input.

    Inputs tagged with ``metadata.kind == "interactive_input"`` carry a
    serialized ``InteractiveInput`` so a host without an interaction handler
    can still resume a pending interrupt as a new input.
    """

    if content.metadata.get("kind") == INTERACTIVE_INPUT_METADATA_KIND:
        return InteractiveInput.model_validate(json_value_to_builtin(content.content))
    return harness_input_text(content)


__all__ = [
    "ADAPTER_VERSION",
    "AgentFactory",
    "DeepAgentHarness",
    "INTERACTIVE_INPUT_METADATA_KIND",
    "PROVIDER_NAME",
    "STREAM_RESTART_EVENT_TYPE",
    "enable_model_stream_events",
]
