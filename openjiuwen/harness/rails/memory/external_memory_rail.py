# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ExternalMemoryRail — external memory adapter."""

import asyncio
import json
import time
from collections import OrderedDict
from typing import Dict, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.foundation.tool.function.function import LocalFunction
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, RunKind
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.core.memory.external.provider import MemoryProvider
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PromptAttachmentKind,
)
from openjiuwen.harness.prompts.sections.external_memory import (
    build_external_memory_section,
)

EXTERNAL_MEMORY_PREFETCH_SECTION = "external_memory_prefetch"

_SYNC_BREAKER_THRESHOLD = 5
_SYNC_BREAKER_COOLDOWN = 120.0
_PREFETCH_CACHE_TTL = 300.0
_PREFETCH_FAILURE_TTL = 30.0
_PREFETCH_CACHE_MAX = 32
_MISS = object()


class ExternalMemoryRail(DeepAgentRail):
    """ExternalMemoryRail — external memory adapter.

    Prefetch runs as a background task started in ``before_invoke`` and its
    result is cached per query text, so an interrupt resume reuses it.

    ``prefetch_wait_seconds`` bounds how long ``before_model_call`` waits for
    the search. The default ``None`` waits up to ``PREFETCH_TIMEOUT`` so the
    first model call always carries memory when the provider answers in time.
    Hosts that prefer latency pass a small number: when the result is not
    ready the call goes out without memory and a later model call of the same
    invoke picks it up (the result is a per-call prompt attachment, not a
    system prompt section, so attaching it late does not change the cached
    prompt prefix). A single-call invoke then answers without memory.
    """

    priority = 75
    PREFETCH_TIMEOUT = 5.0

    def __init__(
        self,
        provider: MemoryProvider,
        *,
        user_id: str = "__default__",
        scope_id: str = "__default__",
        session_id: str = "__default__",
        thread_id: Optional[str] = None,
        prefetch_wait_seconds: float | None = None,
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
        # Abilities this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key, while
        # the card identity tells uninit whether this rail is still the owner or
        # another rail has since taken the name over.
        self._owned_tool_cards: Dict[str, ToolCard] = {}
        self.system_prompt_builder = None
        self.attachment_manager = None
        # Prefetch results by query text: query -> (expires_at, raw_context)
        self._prefetch_wait_seconds = prefetch_wait_seconds
        self._prefetch_results: OrderedDict[str, tuple[float, str | None]] = OrderedDict()
        self._prefetch_tasks: dict[str, asyncio.Task] = {}
        # Last user message in history -> query searched for it. An interrupt
        # resume carries no raw_query, only the host-wrapped message.
        self._query_by_message: OrderedDict[str, str] = OrderedDict()
        # Session id -> user text of the turn not yet synced, so a turn that
        # finishes in an interrupt resume is still stored.
        self._pending_turn_query: OrderedDict[str, str] = OrderedDict()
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

        for task in list(self._prefetch_tasks.values()):
            if not task.done():
                task.cancel()
        self._prefetch_tasks.clear()
        self._prefetch_results.clear()
        self._query_by_message.clear()
        self._pending_turn_query.clear()

        # Remove prompt sections
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section(SectionName.EXTERNAL_MEMORY)
            self.system_prompt_builder.remove_section(EXTERNAL_MEMORY_PREFETCH_SECTION)
            self.system_prompt_builder = None
        self.attachment_manager = None
        
        # Async shutdown via LspRail pattern
        try:
            loop = asyncio.get_running_loop()

            async def _shutdown_with_timeout():
                try:
                    await asyncio.wait_for(self._provider.shutdown(), timeout=10.0)
                except asyncio.TimeoutError:
                    logger.warning("[ExternalMemoryRail] provider shutdown timed out")
                except Exception as e:
                    logger.warning(f"[ExternalMemoryRail] provider shutdown error: {e}")

            future = asyncio.run_coroutine_threadsafe(_shutdown_with_timeout(), loop)
            future.result(timeout=15.0)
        except RuntimeError:
            try:
                asyncio.run(self._provider.shutdown())
            except Exception as exc:
                logger.warning(f"[ExternalMemoryRail] shutdown failed: {exc}")
        except Exception as exc:
            logger.warning(f"[ExternalMemoryRail] shutdown failed: {exc}")
        
        self._initialized = False
    
    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        if not self._initialized:
            try:
                await self._provider.initialize(
                    user_id=self._user_id,
                    scope_id=self._scope_id,
                    session_id=self._session_id,
                    thread_id=self._thread_id,
                )
                self._initialized = True
                logger.info(f"[ExternalMemoryRail] Provider '{self._provider.name}' initialized")
            except Exception as e:
                logger.error(f"[ExternalMemoryRail] Provider initialize failed: {e}")
                return
        if isinstance(getattr(ctx.inputs, "query", None), InteractiveInput):
            # Interrupt resume: no user text here, before_model_call resolves it.
            return
        query = self._resolve_user_text_for_memory(ctx)
        self._remember_turn_query(ctx, query)
        if query and self._cached_prefetch(query) is _MISS:
            self._start_prefetch(query)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        if not self._initialized:
            await self._clear_prefetch_attachment(ctx)
            return

        # Remove old cached prefetch section
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section(EXTERNAL_MEMORY_PREFETCH_SECTION)

        query = self._resolve_prefetch_query(ctx)
        if not query:
            await self._clear_prefetch_attachment(ctx)
            return

        raw_context = self._cached_prefetch(query)
        if raw_context is _MISS:
            task = self._start_prefetch(query)
            wait = self._prefetch_wait_seconds
            timeout = self.PREFETCH_TIMEOUT if wait is None else max(float(wait), 0.0)
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if not done:
                # Not ready yet: this call goes without memory; a later call of
                # this invoke attaches it once the background search finishes.
                logger.info(
                    "[ExternalMemoryRail] prefetch not ready after %.2fs; model call sent without memory",
                    timeout,
                )
                await self._clear_prefetch_attachment(ctx)
                return
            raw_context = self._cached_prefetch(query)
            if raw_context is _MISS:
                raw_context = None

        if raw_context:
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
            except ValueError as exc:
                logger.warning("[ExternalMemoryRail] skip prefetch prompt attachment: %s", exc)
        else:
            await self._clear_prefetch_attachment(ctx)

    def _session_key(self, ctx: AgentCallbackContext) -> str:
        session = getattr(ctx, "session", None)
        return str(session.get_session_id()) if session is not None else self._session_id

    def _remember_turn_query(self, ctx: AgentCallbackContext, query: str) -> None:
        """Start a new turn. Background runs are never synced, and their resume loses run_kind."""
        key = self._session_key(ctx)
        self._pending_turn_query.pop(key, None)
        if not query or self._is_background_run(ctx):
            return
        self._pending_turn_query[key] = query
        while len(self._pending_turn_query) > _PREFETCH_CACHE_MAX:
            self._pending_turn_query.popitem(last=False)

    def _resolve_prefetch_query(self, ctx: AgentCallbackContext) -> str:
        """Query for this model call; a resume maps back to the query of the interrupted run."""
        query = self._resolve_user_text_for_memory(ctx)
        message = self._last_user_text(getattr(ctx.inputs, "messages", None))
        if not query or not message:
            return query
        if query == message:
            return self._query_by_message.get(message, query)
        self._query_by_message[message] = query
        self._query_by_message.move_to_end(message)
        while len(self._query_by_message) > _PREFETCH_CACHE_MAX:
            self._query_by_message.popitem(last=False)
        return query

    def _cached_prefetch(self, query: str):
        """Cached raw context for ``query`` (may be ``None``), or ``_MISS``."""
        entry = self._prefetch_results.get(query)
        if entry is None:
            return _MISS
        expires_at, raw_context = entry
        if time.monotonic() >= expires_at:
            self._prefetch_results.pop(query, None)
            return _MISS
        return raw_context

    def _store_prefetch(self, query: str, raw_context: Optional[str], ttl: float) -> None:
        self._prefetch_results[query] = (time.monotonic() + ttl, raw_context)
        self._prefetch_results.move_to_end(query)
        while len(self._prefetch_results) > _PREFETCH_CACHE_MAX:
            self._prefetch_results.popitem(last=False)

    def _start_prefetch(self, query: str) -> asyncio.Task:
        """Return the in-flight search for ``query``, starting one if needed."""
        task = self._prefetch_tasks.get(query)
        if task is None or task.done():
            task = asyncio.create_task(self._run_prefetch(query))
            self._prefetch_tasks[query] = task
        return task

    async def _run_prefetch(self, query: str) -> None:
        try:
            raw_context = await asyncio.wait_for(
                self._provider.prefetch(
                    query, user_id=self._user_id, scope_id=self._scope_id,
                ),
                timeout=self.PREFETCH_TIMEOUT,
            )
            self._store_prefetch(query, raw_context, _PREFETCH_CACHE_TTL)
        except asyncio.TimeoutError:
            logger.warning("[ExternalMemoryRail] prefetch timeout")
            self._store_prefetch(query, None, _PREFETCH_FAILURE_TTL)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("[ExternalMemoryRail] prefetch failed: %s", e)
            self._store_prefetch(query, None, _PREFETCH_FAILURE_TTL)
        finally:
            if self._prefetch_tasks.get(query) is asyncio.current_task():
                self._prefetch_tasks.pop(query, None)

    async def _clear_prefetch_attachment(self, ctx: AgentCallbackContext) -> None:
        if self.attachment_manager is None:
            return
        try:
            await self.attachment_manager.bind_context(ctx).clear_section(EXTERNAL_MEMORY_PREFETCH_SECTION)
        except ValueError as exc:
            logger.warning("[ExternalMemoryRail] skip clearing prefetch prompt attachment: %s", exc)
    
    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        if not self._initialized:
            return
        if self._is_background_run(ctx):
            return
        
        if self._sync_consecutive_failures >= _SYNC_BREAKER_THRESHOLD:
            if time.monotonic() < self._sync_breaker_until:
                return
            self._sync_consecutive_failures = 0
        
        output = self._extract_assistant_output(ctx)
        if not output:
            # Interrupted: keep the pending query for the resume that finishes the turn.
            return
        pending = self._pending_turn_query.pop(self._session_key(ctx), "")
        is_resume = isinstance(getattr(ctx.inputs, "query", None), InteractiveInput)
        query = pending if is_resume and pending else self._resolve_user_text_for_memory(ctx)
        if not query:
            return
        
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
                await self._provider.sync_turn(
                    query, output,
                    user_id=self._user_id,
                    scope_id=self._scope_id,
                    session_id=self._session_id,
                    thread_id=self._thread_id,
                )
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
    def _last_user_text(messages) -> str:
        """Text of the last non-empty user message, or an empty string."""
        for msg in reversed(messages or []):
            # Handle dict and object with role attribute
            is_dict = isinstance(msg, dict)
            role = msg.get("role") if is_dict else getattr(msg, "role", None)
            if role != "user":
                continue
            content = msg.get("content") if is_dict else getattr(msg, "content", None)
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
        return ""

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
        text = ExternalMemoryRail._last_user_text(getattr(ctx.inputs, "messages", None))
        if text:
            return text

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
                getattr(ctx.inputs, "session_id", "unknown")
                if hasattr(ctx.inputs, "session_id")
                else "unknown"
            )
            
            logger.warning(
                f"[ExternalMemoryRail] Cannot extract assistant output: result missing. "
                f"session_id={session_id}"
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
    
