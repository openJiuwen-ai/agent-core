# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ExternalMemoryRail — external memory adapter."""

import asyncio
import json
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from opentelemetry import trace

from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.timing_log import emit_timing
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.foundation.tool.function.function import LocalFunction
from openjiuwen.core.memory.external.provider import MemoryProvider
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, RunKind
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_OPERATION_NAME,
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.extensions.observability.span_context import (
    MEMORY_TRACER_NAME,
    bind_root_span_context,
    get_bound_root_span,
    get_current_request_id,
    set_current_request_id,
)
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PromptAttachmentKind,
)
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.prompts.sections.external_memory import (
    build_external_memory_section,
)
from openjiuwen.harness.rails.base import DeepAgentRail

EXTERNAL_MEMORY_PREFETCH_SECTION = "external_memory_prefetch"
_PREFETCH_SPAN_NAME = "jiuwen.memory.prefetch"
_PREFETCH_TOKENS_KEY = "_external_memory_prefetch_tokens"

_SYNC_BREAKER_THRESHOLD = 5
_SYNC_BREAKER_COOLDOWN = 120.0
_RESUME_REUSE_SECONDS = 300.0
_INTERRUPTED_TURNS_MAX = 32


@dataclass
class _InterruptedTurn:
    """A turn waiting for an interrupt resume, which carries no user text itself."""

    query: str
    background: bool
    context: Optional[str] = None
    searched_at: float = 0.0


@dataclass
class _PrefetchState:
    # Streaming model hooks run in a child task. Share this holder (not just a
    # ContextVar assignment) so the outer invoke can cancel the request too.
    task: Optional[asyncio.Task] = None
    early_query: Optional[str] = None
    recall_key: Optional[tuple[str, str, str]] = None
    closed: bool = False
    searched_at: float = 0.0
    # Set only when this invoke resumes an interrupted turn.
    turn: Optional[_InterruptedTurn] = None


@dataclass
class _PreparedRecall:
    state: _PrefetchState
    init: asyncio.Task
    detach: Callable[[], None]

    def cancel(self) -> None:
        self.state.closed = True
        self.init.cancel()
        if self.state.task is not None:
            self.state.task.cancel()


def _finished_prefetch_result(task: Optional[asyncio.Task]) -> Optional[str]:
    """Result of a prefetch that already finished; None while pending or cancelled."""
    if task is None or not task.done() or task.cancelled():
        return None
    return task.result()


def _memory_root(request_id: Optional[str] = None) -> Optional[trace.Span]:
    # Capture before scheduling or waiting. The request may end before the task starts.
    with suppress(Exception):
        root = get_bound_root_span()
        if root is None or request_id is None:
            return root
        # Team roots may carry the request ID only in the current binding.
        owner = root.attributes.get(OJ_REQUEST_ID) or get_current_request_id()
        if request_id and owner == request_id:
            return root
    return None


@contextmanager
def _memory_span(name: str, root: Optional[trace.Span]):
    stack = ExitStack()
    span = None
    with suppress(Exception):
        # A finished parent still has a valid span context.
        if root is not None and root.get_span_context().is_valid:
            source = getattr(root, "attributes", None) or {}
            attrs = {
                OJ_SESSION_ID: source.get(OJ_SESSION_ID, ""),
                OJ_REQUEST_ID: source.get(OJ_REQUEST_ID) or get_current_request_id(),
                OJ_AGENT_MODE: source.get(OJ_AGENT_MODE, ""),
            }
            if name == _PREFETCH_SPAN_NAME:
                attrs[GEN_AI_OPERATION_NAME] = "search_memory"
            from openjiuwen.extensions.observability.setup import get_tracer

            candidate = stack.enter_context(
                get_tracer(MEMORY_TRACER_NAME).start_as_current_span(
                    name,
                    context=trace.set_span_in_context(root),
                    attributes=attrs,
                    record_exception=False,
                    set_status_on_exception=False,
                )
            )
            if candidate.is_recording():
                span = candidate

    if span is None:
        # Keep plugin events off an unrelated outer span when recording is unavailable.
        with suppress(Exception):
            stack.enter_context(bind_root_span_context(None, session_id="", request_id=""))

    try:
        yield span
    except BaseException:
        if span is not None:
            with suppress(Exception):
                span.set_status(trace.StatusCode.ERROR)
        raise
    finally:
        with suppress(Exception):
            stack.close()


class ExternalMemoryRail(DeepAgentRail):
    """External memory adapter with bounded, best-effort prefetch.

    The first model call waits up to 300 ms for recalled context. Later model
    calls poll the same task without waiting. Requests retain a five-second
    timeout and retry twice in the background (after one and two seconds).
    Results, including empty results and exhausted retries, live for one invoke;
    pending requests are cancelled when that invoke finishes or is interrupted.
    An interrupt resume continues the same turn: it reuses the turn's query and a
    result up to five minutes old, and the finished turn is synced once.
    Explicit memory tools and sync_turn keep their existing behavior.
    """

    priority = 75
    PREFETCH_TIMEOUT = 5.0
    PREFETCH_WAIT_BUDGET = 0.3
    PREFETCH_MAX_ATTEMPTS = 3
    PREFETCH_RETRY_DELAY = 1.0
    # Bound unclaimed work even for hosts without a request-finally callback.
    PREPARE_TIMEOUT = 60.0

    def __init__(
        self,
        provider: MemoryProvider,
        *,
        user_id: str = "__default__",
        scope_id: str = "__default__",
        session_id: str = "__default__",
        thread_id: Optional[str] = None,
    ):
        super().__init__()
        self._provider = provider
        self._user_id = user_id
        self._scope_id = scope_id
        self._session_id = session_id
        # 业务对话 ID（thread_id）：PC 端 OfficeAce 记忆 sync_turn 上报
        # pc-threads/{thread_id}/messages 用它。云端 provider 不消费。
        self._thread_id = thread_id
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._shutdown_task: Optional[asyncio.Task] = None
        # Abilities this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key, while
        # the card identity tells uninit whether this rail is still the owner or
        # another rail has since taken the name over.
        self._owned_tool_cards: Dict[str, ToolCard] = {}
        self.system_prompt_builder = None
        self.attachment_manager = None
        # DeepAgent invoke hooks and inner ReAct model hooks have different ctx
        # objects but share an async context. Isolate nested/concurrent invokes
        # without treating each model ctx as a new query or caching object IDs.
        self._prefetch_state: ContextVar[Optional[_PrefetchState]] = ContextVar(
            "external_memory_prefetch_state",
            default=None,
        )
        self._pending_prefetch_tasks: set[asyncio.Task] = set()
        self._prepared: dict[str, _PreparedRecall] = {}
        # Flash can run model callbacks in a task created before before_invoke.
        # Its ContextVar snapshot cannot see the new invocation.
        # The scheduler also copies RunContext. Keep invocation ownership
        # distinct even when a parent request ID is shared by multiple runs.
        self._active_recalls: dict[int, _PrefetchState] = {}
        # Session id -> interrupted turn
        self._interrupted_turns: OrderedDict[str, _InterruptedTurn] = OrderedDict()
        # Serialized sync_turn + circuit breaker
        self._sync_task: Optional[asyncio.Task] = None
        self._sync_consecutive_failures: int = 0
        self._sync_breaker_until: float = 0.0

    def init(self, agent) -> None:
        super().init(agent)
        self.system_prompt_builder = getattr(agent, "system_prompt_builder", None)
        self.attachment_manager = getattr(agent, "prompt_attachment_manager", None)
        self._register_provider_tools(agent)
        # Inject provider's static system prompt block
        if self.system_prompt_builder:
            prompt_block = self._provider.system_prompt_block()
            if prompt_block:
                lang = getattr(self.system_prompt_builder, "language", "cn")
                section = build_external_memory_section(prompt_block, language=lang)
                if section:
                    self.system_prompt_builder.add_section(section)

    def uninit(self, agent) -> None:
        for prepared in self._prepared.values():
            prepared.detach()
            prepared.state.closed = True
            self._pending_prefetch_tasks.add(prepared.init)
        self._prepared.clear()
        for task in tuple(self._pending_prefetch_tasks):
            try:
                task.cancel()
            except Exception as exc:
                # The owning loop may already be closed during synchronous
                # teardown. Still release every other resource below.
                logger.warning("[ExternalMemoryRail] cancel prefetch task failed: %s", exc)
        self._pending_prefetch_tasks.clear()
        self._active_recalls.clear()
        self._interrupted_turns.clear()
        self._prefetch_state.set(None)
        # Unregister tools owned by this rail from the agent
        if hasattr(agent, "ability_manager"):
            for tool_name, tool_card in list(self._owned_tool_cards.items()):
                if agent.ability_manager.get(tool_name) is not tool_card:
                    # Another rail re-registered the name after this rail did
                    # and now owns both the card and the live instance; tearing
                    # it down here would unregister that rail's tool.
                    continue
                try:
                    agent.ability_manager.remove_ability(tool_name)
                except Exception as exc:
                    logger.warning(f"[ExternalMemoryRail] remove tool '{tool_name}' failed: {exc}")
        self._owned_tool_cards.clear()

        # Remove prompt sections
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section(SectionName.EXTERNAL_MEMORY)
            self.system_prompt_builder.remove_section(EXTERNAL_MEMORY_PREFETCH_SECTION)
            self.system_prompt_builder = None
        self.attachment_manager = None

        # Waiting synchronously here would block the loop that runs shutdown.
        try:
            loop = asyncio.get_running_loop()

            async def _shutdown_with_timeout():
                try:
                    # An in-flight initialize must finish before the provider is closed.
                    async with self._init_lock:
                        await asyncio.wait_for(self._provider.shutdown(), timeout=10.0)
                except asyncio.TimeoutError:
                    logger.warning("[ExternalMemoryRail] provider shutdown timed out")
                except Exception as e:
                    logger.warning(f"[ExternalMemoryRail] provider shutdown error: {e}")

            if self._shutdown_task is None or self._shutdown_task.done():
                self._shutdown_task = loop.create_task(_shutdown_with_timeout())
        except RuntimeError:
            try:
                asyncio.run(self._provider.shutdown())
            except Exception as exc:
                logger.warning(f"[ExternalMemoryRail] shutdown failed: {exc}")
        except Exception as exc:
            logger.warning(f"[ExternalMemoryRail] shutdown failed: {exc}")

        self._initialized = False

    async def _initialize(self, ctx=None, request_id=None) -> None:
        if self._initialized:
            return
        shutdown_task = self._shutdown_task
        # Shutdown also takes the init lock, so wait outside it.
        if shutdown_task is not None and not shutdown_task.done():
            owner = shutdown_task.get_loop()
            if owner is asyncio.get_running_loop():
                await asyncio.shield(shutdown_task)
            elif owner.is_closed():
                # An interrupted shutdown may still hold the old loop's lock.
                self._init_lock = asyncio.Lock()
            else:
                logger.warning("[ExternalMemoryRail] shutdown pending on another loop, skipping initialization")
                return

        async with self._init_lock:
            if self._initialized or self._shutdown_task is not shutdown_task:
                return
            self._shutdown_task = None
            try:
                emit_timing("memory_init_start", ctx=ctx, request_id=request_id, session_id=self._session_id)
                await self._provider.initialize(
                    user_id=self._user_id,
                    scope_id=self._scope_id,
                    session_id=self._session_id,
                    thread_id=self._thread_id,
                )
                if self._shutdown_task is not None:  # Unregistered while initialize was running.
                    return
                self._initialized = True
                emit_timing("memory_init_end", ctx=ctx, request_id=request_id,
                            session_id=self._session_id, provider=self._provider.name)
                logger.info(f"[ExternalMemoryRail] Provider '{self._provider.name}' initialized")
            except Exception as e:
                logger.error(f"[ExternalMemoryRail] Provider initialize failed: {e}")

    def prepare_recall(self, request_id: str, query: str) -> None:
        """Start one cold search per request. Discard unused work when leaving the request scope."""
        if not request_id or not query.strip() or request_id in self._prepared:
            return
        if getattr(self._provider, "prefetch_on_invoke", False) is not True:
            return
        state = _PrefetchState(early_query=query.strip())

        async def prepare():
            await self._initialize(request_id=request_id)
            if self._initialized and not state.closed:
                self._start_prefetch(None, state, state.early_query, request_id=request_id)

        def expire():
            current = self._prepared.get(request_id)
            if current is not None and current.state is state:
                self._prepared.pop(request_id)
                current.detach()
                current.cancel()

        def owner_done(task):
            if task.cancelled():
                expire()

        def detach():
            timer.cancel()
            if owner is not None:
                owner.remove_done_callback(owner_done)

        owner = asyncio.current_task()
        timer = asyncio.get_running_loop().call_later(self.PREPARE_TIMEOUT, expire)
        entry = _PreparedRecall(state, asyncio.create_task(prepare()), detach)
        self._prepared[request_id] = entry
        if owner is not None:
            owner.add_done_callback(owner_done)

    async def discard_prepared_recall(self, request_id: str) -> None:
        entry = self._prepared.pop(request_id, None)
        if entry is not None:
            entry.detach()
            entry.cancel()
            await asyncio.gather(entry.init, return_exceptions=True)
            if entry.state.task is not None:
                await asyncio.gather(entry.state.task, return_exceptions=True)

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        turn = self._take_interrupted_turn(ctx)
        state = _PrefetchState(turn=turn)
        tokens = ctx.extra.setdefault(_PREFETCH_TOKENS_KEY, {})
        run = getattr(ctx.inputs, "run_context", None)
        extra = getattr(run, "extra", None)
        extra = extra if isinstance(extra, dict) else {}
        raw = extra.get("raw_query")
        resuming = turn is not None or isinstance(getattr(ctx.inputs, "query", None), InteractiveInput)
        if resuming or not isinstance(raw, str) or self._is_background_run(ctx):
            raw = ""
        rid = extra.get("request_id")
        # Claim before yielding. Other requests share initialization, never cancellation.
        entry = self._prepared.pop(rid, None) if isinstance(rid, str) else None
        if entry is not None:
            entry.detach()
            prepared = entry.state
            if raw and prepared.early_query == raw.strip():
                try:
                    await entry.init
                except asyncio.CancelledError:
                    entry.cancel()
                    raise
                if prepared.task is not None:
                    state = prepared
            else:
                entry.cancel()
        tokens[self] = (self._prefetch_state.set(state), state)
        cleanup = getattr(ctx, "_invoke_cleanup", None)
        if cleanup is not None:
            cleanup.callback(self._finish_prefetch, ctx)
        await self._initialize(ctx)
        if self._initialized and state.task is None:
            query = raw.strip()
            if query and getattr(self._provider, "prefetch_on_invoke", False) is True:
                state.early_query = query
                self._start_prefetch(ctx, state, query)
        if state.early_query and isinstance(rid, str) and rid:
            state.recall_key = (rid, self._session_key(ctx), state.early_query)
            self._active_recalls[id(state)] = state

    def _start_prefetch(self, ctx, state: _PrefetchState, query: str, request_id=None) -> None:
        state.searched_at = time.monotonic()
        emit_timing("memory_recall_start", ctx=ctx, request_id=request_id, session_id=self._session_id)
        root = _memory_root(request_id)

        async def _prefetch():
            with _memory_span(_PREFETCH_SPAN_NAME, root) as span:
                return await self._prefetch_with_retry(query, request_id=request_id, span=span)

        state.task = asyncio.create_task(_prefetch())
        self._pending_prefetch_tasks.add(state.task)
        state.task.add_done_callback(self._pending_prefetch_tasks.discard)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        if not self._initialized:
            await self._clear_prefetch_attachment(ctx)
            return

        # Remove old cached prefetch section
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section(EXTERNAL_MEMORY_PREFETCH_SECTION)

        raw_context = await self._get_prefetched_context(ctx)

        if raw_context:
            emit_timing("memory_attach_start", ctx=ctx, session_id=self._session_id)
            fenced = self._build_memory_context_block(raw_context)
            if self.attachment_manager is None:
                logger.warning(
                    "[ExternalMemoryRail] prompt attachment manager is unavailable; skip prefetch attachment"
                )
                return
            writer = self.attachment_manager.bind_context(ctx)
            try:
                await writer.add_section(
                    section=EXTERNAL_MEMORY_PREFETCH_SECTION,
                    content=fenced,
                    kind=PromptAttachmentKind.MEMORY,
                    source="agent_core.external_memory_rail",
                    priority=55,
                    metadata={"provider": self._provider.name},
                    content_kind="text/markdown",
                )
                emit_timing("memory_attach_end", ctx=ctx, session_id=self._session_id, provider=self._provider.name)
            except ValueError as exc:
                logger.warning("[ExternalMemoryRail] skip prefetch prompt attachment: %s", exc)
        else:
            await self._clear_prefetch_attachment(ctx)

    async def _get_prefetched_context(self, ctx: AgentCallbackContext) -> Optional[str]:
        state = self._prefetch_state.get()
        run = ctx.extra.get("run_context")
        extra = getattr(run, "extra", None)
        rid = extra.get("request_id") if isinstance(extra, dict) else None
        key = None
        match_by_request = state is None or state.recall_key is not None
        if isinstance(rid, str) and rid and match_by_request:
            key = (rid, self._session_key(ctx), self._resolve_user_text_for_memory(ctx))
            if state is None or state.recall_key != key:
                # The local invocation wins. A separate task may borrow only
                # an unambiguous match, otherwise perform an independent lookup.
                matches = [item for item in self._active_recalls.values() if item.recall_key == key]
                state = matches[0] if len(matches) == 1 else None
        if state is None:
            state = _PrefetchState(recall_key=key)
            self._prefetch_state.set(state)
        if state.closed:
            return None
        first_wait = state.task is None or state.early_query is not None
        if state.early_query is not None:
            if state.early_query != self._resolve_user_text_for_memory(ctx):
                state.task.cancel()
                state.task = None
            state.early_query = None
        if state.task is None:
            turn = state.turn
            if (
                turn is not None
                and turn.context is not None
                and time.monotonic() - turn.searched_at < _RESUME_REUSE_SECONDS
            ):
                return turn.context
            query = turn.query if turn is not None else self._resolve_user_text_for_memory(ctx)
            if not query:
                return None
            self._start_prefetch(ctx, state, query)
        task = state.task
        if first_wait:
            try:
                # wait() leaves the request running when the foreground budget
                # expires. Only the first consumer pays this budget.
                if not task.done():
                    await asyncio.wait({task}, timeout=self.PREFETCH_WAIT_BUDGET)
                emit_timing("memory_wait_done", ctx=ctx, session_id=self._session_id)
            except asyncio.CancelledError:
                task.cancel()
                raise
            if not task.done():
                emit_timing("memory_wait_pending", ctx=ctx, session_id=self._session_id)
                logger.debug("[ExternalMemoryRail] prefetch continuing in background")
        if not task.done() or task.cancelled():
            return None
        return task.result()

    async def _prefetch_with_retry(
        self, query: str, *, request_id: Optional[str] = None, span: Optional[trace.Span] = None
    ) -> Optional[str]:
        if request_id:
            # The cold task starts before the model routing hook binds the request.
            with suppress(Exception):
                set_current_request_id(request_id)
        for attempt in range(self.PREFETCH_MAX_ATTEMPTS):
            if attempt:
                await asyncio.sleep(self.PREFETCH_RETRY_DELAY * (2 ** (attempt - 1)))
            try:
                return await asyncio.wait_for(
                    self._provider.prefetch(query, user_id=self._user_id, scope_id=self._scope_id),
                    timeout=self.PREFETCH_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[ExternalMemoryRail] prefetch timeout (attempt %s/%s)", attempt + 1, self.PREFETCH_MAX_ATTEMPTS
                )
            except Exception:
                logger.exception(
                    "[ExternalMemoryRail] prefetch failed (attempt %s/%s)", attempt + 1, self.PREFETCH_MAX_ATTEMPTS
                )
        if span is not None:
            with suppress(Exception):
                span.set_status(trace.StatusCode.ERROR)
        return None

    def _finish_prefetch(self, ctx: AgentCallbackContext) -> None:
        tokens = ctx.extra.get(_PREFETCH_TOKENS_KEY, {})
        binding = tokens.pop(self, None)
        if binding is None:
            return
        token, state = binding
        self._active_recalls.pop(id(state), None)
        state.closed = True
        if state.task is not None and not state.task.done():
            state.task.cancel()
        self._prefetch_state.reset(token)

    def _session_key(self, ctx: AgentCallbackContext) -> str:
        session = getattr(ctx, "session", None)
        return str(session.get_session_id()) if session is not None else self._session_id

    def _take_interrupted_turn(self, ctx: AgentCallbackContext) -> Optional[_InterruptedTurn]:
        """Return the turn this invoke resumes; a new user message drops it."""
        turn = self._interrupted_turns.pop(self._session_key(ctx), None)
        return turn if isinstance(getattr(ctx.inputs, "query", None), InteractiveInput) else None

    def _keep_interrupted_turn(self, ctx: AgentCallbackContext, state: Optional[_PrefetchState]) -> None:
        turn = state.turn if state is not None else None
        if turn is None:
            if isinstance(getattr(ctx.inputs, "query", None), InteractiveInput):
                return
            query = self._resolve_user_text_for_memory(ctx)
            if not query:
                return
            turn = _InterruptedTurn(query=query, background=self._is_background_run(ctx))
        context = _finished_prefetch_result(state.task if state is not None else None)
        if context is not None:
            turn.context = context
            turn.searched_at = state.searched_at
        key = self._session_key(ctx)
        self._interrupted_turns[key] = turn
        self._interrupted_turns.move_to_end(key)
        while len(self._interrupted_turns) > _INTERRUPTED_TURNS_MAX:
            self._interrupted_turns.popitem(last=False)

    async def _clear_prefetch_attachment(self, ctx: AgentCallbackContext) -> None:
        if self.attachment_manager is None:
            return
        try:
            await self.attachment_manager.bind_context(ctx).clear_section(EXTERNAL_MEMORY_PREFETCH_SECTION)
        except ValueError as exc:
            logger.warning("[ExternalMemoryRail] skip clearing prefetch prompt attachment: %s", exc)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        state = self._prefetch_state.get()
        self._finish_prefetch(ctx)
        if not self._initialized:
            return
        output = self._extract_assistant_output(ctx)
        if not output:
            self._keep_interrupted_turn(ctx, state)
            return
        turn = state.turn if state is not None else None
        # A resume loses run_kind, so the turn remembers it.
        if self._is_background_run(ctx) or (turn is not None and turn.background):
            return
        # Late or repeated resume: its turn is already finished or unknown.
        if turn is None and isinstance(getattr(ctx.inputs, "query", None), InteractiveInput):
            return

        if self._sync_consecutive_failures >= _SYNC_BREAKER_THRESHOLD:
            if time.monotonic() < self._sync_breaker_until:
                return
            self._sync_consecutive_failures = 0

        # Use a unified user text resolution method to ensure consistency between prefetch and sync_turn
        query = turn.query if turn is not None else self._resolve_user_text_for_memory(ctx)
        if not query:
            return

        root = _memory_root()

        # Serialize: wait for previous sync_turn to complete
        if self._sync_task and not self._sync_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._sync_task), timeout=5.0)
            except asyncio.TimeoutError:
                logger.warning(
                    "[ExternalMemoryRail] Previous sync_turn task timed out after 5s, "
                    "proceeding with new sync (potential race condition)"
                )
            except Exception as exc:
                logger.warning(f"[ExternalMemoryRail] Error waiting for sync task: {exc}")

        async def _serialized_sync():
            try:
                emit_timing("memory_sync_start", session_id=self._session_id, provider=self._provider.name)
                with _memory_span("jiuwen.memory.sync_turn", root):
                    await self._provider.sync_turn(
                        query,
                        output,
                        user_id=self._user_id,
                        scope_id=self._scope_id,
                        session_id=self._session_id,
                        thread_id=self._thread_id,
                    )
                emit_timing("memory_sync_end", session_id=self._session_id, provider=self._provider.name)
                self._sync_consecutive_failures = 0
            except Exception as e:
                self._sync_consecutive_failures += 1
                if self._sync_consecutive_failures >= _SYNC_BREAKER_THRESHOLD:
                    self._sync_breaker_until = time.monotonic() + _SYNC_BREAKER_COOLDOWN
                    logger.warning(
                        f"[ExternalMemoryRail] sync_turn failed {self._sync_consecutive_failures} "
                        f"times consecutively, circuit breaker open for {_SYNC_BREAKER_COOLDOWN}s: {e}"
                    )
                else:
                    logger.warning(f"[ExternalMemoryRail] sync_turn failed: {e}")

        self._sync_task = asyncio.create_task(_serialized_sync())

    # ---- Tool registration ----

    def _register_provider_tools(self, agent) -> None:
        if not hasattr(agent, "ability_manager"):
            return
        try:
            schemas = self._provider.get_tool_schemas()
            for schema in schemas:
                tool_name = schema.get("name", "")
                if not tool_name:
                    continue

                tool_id = f"external_memory_{self._provider.name}_{tool_name}"
                tool_card = ToolCard(
                    id=tool_id,
                    name=tool_name,
                    description=schema.get("description", ""),
                    input_params=schema.get("parameters", {}),
                )

                captured_provider = self._provider
                captured_name = tool_name

                async def _tool_func(captured_name=captured_name, captured_provider=captured_provider, **kwargs):
                    result_str = await captured_provider.handle_tool_call(captured_name, kwargs)
                    try:
                        return json.loads(result_str)
                    except json.JSONDecodeError:
                        return {"result": result_str}

                local_func = LocalFunction(card=tool_card, func=_tool_func)

                result = agent.ability_manager.add_ability(tool_card, local_func)
                if result.added:
                    self._owned_tool_cards[tool_name] = tool_card
                    logger.info(f"[ExternalMemoryRail] Registered tool: {tool_name}")
        except Exception as e:
            logger.error(f"[ExternalMemoryRail] Failed to register provider tools: {e}")

    # ---- Helper methods ----

    @staticmethod
    def _is_background_run(ctx: AgentCallbackContext) -> bool:
        inputs = ctx.inputs
        for method_name in ("is_heartbeat", "is_cron"):
            method = getattr(inputs, method_name, None)
            if callable(method) and method():
                return True

        run_kind = getattr(inputs, "run_kind", None)
        if run_kind in (RunKind.HEARTBEAT, RunKind.CRON):
            return True
        if isinstance(run_kind, str):
            return run_kind in {RunKind.HEARTBEAT.value, RunKind.CRON.value}
        return False

    @staticmethod
    def _resolve_user_text_for_memory(ctx: AgentCallbackContext) -> str:
        """Resolve user text for memory storage.

        Priority rules:
        1. RunContext.extra["raw_query"]
        2. Prefer non-empty ctx.inputs.query
        3. Fallback to last user message in ctx.inputs.messages
        4. Log warning and return empty string if all are empty

        Note: Should use this method consistently for prefetch and sync_turn.

        Args:
            ctx: AgentCallbackContext

        Returns:
            User text string
        """
        # Highest priority: raw query from RunContext.extra
        #   before_model_call: ctx.extra["run_context"] (bridged to ReActAgent)
        #   after_invoke: ctx.inputs.run_context (on DeepAgent)
        run_context = getattr(ctx.inputs, "run_context", None)
        if run_context is None and isinstance(getattr(ctx, "extra", None), dict):
            run_context = ctx.extra.get("run_context")
        if run_context is not None and hasattr(run_context, "extra"):
            mem_query = run_context.extra.get("raw_query", "")
            if isinstance(mem_query, str) and mem_query.strip():
                return mem_query.strip()

        # Prioritize the query field
        if hasattr(ctx.inputs, "query"):
            q = ctx.inputs.query
            if isinstance(q, str) and q.strip():
                return q.strip()

        # Fallback to messages field
        if hasattr(ctx.inputs, "messages"):
            messages = ctx.inputs.messages
            if messages:
                for msg in reversed(messages):
                    # Handle dict and object with role attribute
                    if isinstance(msg, dict):
                        role = msg.get("role")
                    else:
                        role = getattr(msg, "role", None)

                    if role == "user":
                        if isinstance(msg, dict):
                            content = msg.get("content")
                        else:
                            content = getattr(msg, "content", None)

                        if isinstance(content, str) and content.strip():
                            return content.strip()
                        if isinstance(content, list):
                            texts = [
                                p.get("text", "")
                                for p in content
                                if isinstance(p, dict) and p.get("type") == "text" and p.get("text", "").strip()
                            ]
                            if texts:
                                return " ".join(texts).strip()

        # Both query and messages are empty, log warning and return empty string
        session_id = getattr(ctx.inputs, "session_id", "unknown") if hasattr(ctx.inputs, "session_id") else "unknown"
        trace_id = id(ctx) % 10000
        logger.warning(
            f"[ExternalMemoryRail] Cannot resolve user text for memory. "
            f"session_id={session_id}, trace_id={trace_id}, "
            f"has_query={hasattr(ctx.inputs, 'query')}, "
            f"has_messages={hasattr(ctx.inputs, 'messages')}"
        )
        return ""

    @staticmethod
    def _extract_assistant_output(ctx: AgentCallbackContext) -> str:
        """Extract assistant output from after_invoke context.

        Supports multiple result structures:
        - ctx.inputs.result.output (DeepAgent common)
        - ctx.inputs.result.message.content
        - ctx.inputs.result.get("content")

        Args:
            ctx: AgentCallbackContext

        Returns:
            Assistant output string, empty string on parse failure with structured logging
        """
        if not hasattr(ctx.inputs, "result"):
            session_id = (
                getattr(ctx.inputs, "session_id", "unknown") if hasattr(ctx.inputs, "session_id") else "unknown"
            )

            logger.warning(
                f"[ExternalMemoryRail] Cannot extract assistant output: result missing. session_id={session_id}"
            )
            return ""

        result = ctx.inputs.result
        if not isinstance(result, dict):
            return str(result) if result else ""

        # Try multiple output keys
        output_keys = ["output", "message", "content", "text", "response"]
        for key in output_keys:
            if key in result:
                value = result[key]
                if isinstance(value, str) and value.strip():
                    return value.strip()
                # message may be nested structure
                if isinstance(value, dict) and "content" in value:
                    content = value["content"]
                    if isinstance(content, str) and content.strip():
                        return content.strip()

        # Parse failure, log warning and return empty string
        session_id = getattr(ctx.inputs, "session_id", "unknown") if hasattr(ctx.inputs, "session_id") else "unknown"
        logger.warning(
            f"[ExternalMemoryRail] Cannot extract assistant output from result keys. "
            f"session_id={session_id}, available_keys={list(result.keys())}"
        )
        return ""

    @staticmethod
    def _build_memory_context_block(raw_context: str) -> str:
        return (
            "<memory-context>\n"
            "[System note: recalled memory context from long-term memory, NOT new user input.]\n\n"
            f"{raw_context}\n"
            "</memory-context>"
        )
