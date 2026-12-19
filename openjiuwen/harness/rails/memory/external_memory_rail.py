# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ExternalMemoryRail — external memory adapter."""

import asyncio
import json
import time
from typing import Dict, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.foundation.tool.function.function import LocalFunction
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


class ExternalMemoryRail(DeepAgentRail):
    """ExternalMemoryRail — external memory adapter.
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
    ):
        super().__init__()
        self._provider = provider
        self._user_id = user_id
        self._scope_id = scope_id
        self._session_id = session_id
        self._initialized = False
        # Abilities this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key, while
        # the card identity tells uninit whether this rail is still the owner or
        # another rail has since taken the name over.
        self._owned_tool_cards: Dict[str, ToolCard] = {}
        self.system_prompt_builder = None
        self.attachment_manager = None
        # Per-invoke prefetch cache
        self._prefetch_cache: Optional[str] = None
        self._prefetch_invoke_id: Optional[int] = None
        # Close-out state: uninit() schedules provider shutdown on the running
        # loop, so a second uninit() must not schedule it twice.
        self._shutdown_task: Optional[asyncio.Task] = None
        self._shutdown_started = False
        # Serialized sync_turn + circuit breaker
        self._sync_task: Optional[asyncio.Task] = None
        self._sync_consecutive_failures: int = 0
        self._sync_breaker_until: float = 0.0
    
    def init(self, agent) -> None:
        if self._shutdown_task is not None and not self._shutdown_task.done():
            raise RuntimeError(
                "ExternalMemoryRail is closing; await wait_closed() before init()"
            )
        super().init(agent)
        self._shutdown_task = None
        self._shutdown_started = False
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
        
        # Remove prompt sections
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section(SectionName.EXTERNAL_MEMORY)
            self.system_prompt_builder.remove_section(EXTERNAL_MEMORY_PREFETCH_SECTION)
            self.system_prompt_builder = None
        self.attachment_manager = None
        
        # 关闭 provider。uninit() 是同步钩子，宿主一定在已经运行的事件循环里
        # 调用它；此时把协程投回同一个循环再同步等结果，协程永远排不上队，只会
        # 一直等到超时，把宿主的拆除时间全部耗掉。同循环时只调度、不等待，
        # 需要确定清理完成的一方调 wait_closed()。
        self._initialized = False
        if self._shutdown_started:
            return
        self._shutdown_started = True

        async def _shutdown_with_timeout() -> None:
            try:
                await asyncio.wait_for(self._provider.shutdown(), timeout=10.0)
            except asyncio.TimeoutError:
                logger.warning("[ExternalMemoryRail] provider shutdown timed out")
            except Exception as exc:
                logger.warning(f"[ExternalMemoryRail] provider shutdown error: {exc}")

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                asyncio.run(_shutdown_with_timeout())
            except Exception as exc:
                logger.warning(f"[ExternalMemoryRail] shutdown failed: {exc}")
        else:
            self._shutdown_task = loop.create_task(_shutdown_with_timeout())

    async def wait_closed(self) -> None:
        """等待 uninit() 调度的清理跑完。

        取消等待方不会连带取消清理；宿主需要让事件循环继续跑到它结束。
        """
        task = self._shutdown_task
        if task is not None:
            await asyncio.shield(task)
    
    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        # Clear prefetch cache
        self._prefetch_cache = None
        self._prefetch_invoke_id = id(ctx)
        
        if not self._initialized:
            try:
                await self._provider.initialize(
                    user_id=self._user_id,
                    scope_id=self._scope_id,
                    session_id=self._session_id,
                )
                self._initialized = True
                logger.info(f"[ExternalMemoryRail] Provider '{self._provider.name}' initialized")
            except Exception as e:
                logger.error(f"[ExternalMemoryRail] Provider initialize failed: {e}")
        await self.before_model_call(ctx)
    
    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        if not self._initialized:
            await self._clear_prefetch_attachment(ctx)
            return
        
        # Remove old cached prefetch section
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section(EXTERNAL_MEMORY_PREFETCH_SECTION)
        
        # Check prefetch cache
        invoke_id = id(ctx)
        if self._prefetch_invoke_id == invoke_id and self._prefetch_cache is not None:
            raw_context = self._prefetch_cache
        else:
            # Use a unified user text resolution method to resolve query for prefetch
            query = self._resolve_user_text_for_memory(ctx)
            if not query:
                await self._clear_prefetch_attachment(ctx)
                return
            try:
                raw_context = await asyncio.wait_for(
                    self._provider.prefetch(
                        query, user_id=self._user_id, scope_id=self._scope_id,
                    ),
                    timeout=self.PREFETCH_TIMEOUT,
                )
                self._prefetch_cache = raw_context
                self._prefetch_invoke_id = invoke_id
            except asyncio.TimeoutError:
                logger.warning("[ExternalMemoryRail] prefetch timeout")
                await self._clear_prefetch_attachment(ctx)
                return
            except Exception as e:
                logger.error(f"[ExternalMemoryRail] prefetch failed: {e}")
                await self._clear_prefetch_attachment(ctx)
                return
        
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
        
        # Use a unified user text resolution method to ensure consistency between prefetch and sync_turn
        query = self._resolve_user_text_for_memory(ctx)
        output = self._extract_assistant_output(ctx)
        
        if not query or not output:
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
    
