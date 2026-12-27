# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemoryRail implementation for DeepAgent."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.store.base_embedding import EmbeddingConfig
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.memory.lite.config import create_memory_settings
from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, InvokeInputs
from openjiuwen.core.memory.lite.memory_tools import (
    init_memory_manager_async,
)
from openjiuwen.harness.prompts.builder import PromptSection
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentKind
from openjiuwen.harness.prompts.sections.memory import build_memory_section
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.tools.memory import create_memory_tools
from openjiuwen.harness.workspace.host_visible_read import (
    read_host_text,
    sandbox_host_file_is_readable,
)


class MemoryRail(DeepAgentRail):
    """Rail that integrates memory tools and injects memory usage prompts.

    This rail:
    1. Registers memory-related tools to the agent's ability_manager
    2. Injects a memory usage prompt into the system prompt via PromptSection
    3. Initializes and manages the memory index manager

    Configuration:
    - embedding_config: EmbeddingConfig for embedding API (required, passed via constructor)

    Attributes:
        priority: Execution priority (80 = medium-high).
        _initialized: Flag indicating if the rail has been initialized.
        _owned_tool_cards: Tool cards owned by this rail, keyed by tool name.
        _manager_initialized: Flag indicating if memory manager is initialized.
        _embedding_config: EmbeddingConfig for embedding API.
        _language: Language for prompt ('cn' or 'en').
    """

    priority = 80

    def __init__(
        self,
        embedding_config: EmbeddingConfig,
        is_proactive: bool = True,
    ):
        """Initialize MemoryRail.

        Args:
            embedding_config: EmbeddingConfig for embedding API (required).
        """
        super().__init__()
        self._initialized = False
        # Abilities this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key, while
        # the card identity tells uninit whether this rail is still the owner or
        # another rail has since taken the name over.
        self._owned_tool_cards: dict[str, ToolCard] = {}
        self._manager_initialized = False
        self._embedding_config = embedding_config
        self._is_proactive = is_proactive
        self.system_prompt_builder = None
        self._tool_ctx: MemoryToolContext | None = None
        self._is_read_only = False

    def init(self, agent) -> None:
        """Initialize the rail.

        Args:
            agent: DeepAgent instance.
        """
        super().init(agent)
        self.system_prompt_builder = getattr(agent, "system_prompt_builder", None)
        self._register_memory_tools(agent)

    def uninit(self, agent) -> None:
        """Clean up the rail resources."""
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
                    logger.warning(
                        f"[MemoryRail] Failed to remove tool '{tool_name}' "
                        f"from ability_manager: {exc}"
                    )
        self._owned_tool_cards.clear()
        self._initialized = False
        self._manager_initialized = False
        self._tool_ctx = None
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section("memory")
            self.system_prompt_builder.remove_section("daily_memory_context")
            self.system_prompt_builder.remove_section("memory_read_write")
            self.system_prompt_builder = None

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Initialize memory manager and register tools on first invoke.

        Args:
            ctx: Agent callback context.
        """
        if not self._initialized:
            await self._init_memory_manager(ctx)
            self._initialized = True
        self._is_read_only = isinstance(ctx.inputs, InvokeInputs) and (
                    ctx.inputs.is_cron() or ctx.inputs.is_heartbeat())

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Update system_prompt_builder with memory section before model call.

        Args:
            ctx: Agent callback context.
        """
        if self.system_prompt_builder is None:
            return

        builder = self.system_prompt_builder
        manager = getattr(getattr(ctx, "agent", None), "prompt_attachment_manager", None)
        daily_content = None
        if manager is not None and ctx.session is not None:
            writer = manager.bind_context(ctx)
            daily_content = await self._load_recent_daily_memory()
            if daily_content:
                await writer.add_section(
                    "daily_memory_context", daily_content, PromptAttachmentKind.MEMORY,
                    "agent_core.memory_rail", priority=52,
                )
            else:
                await writer.clear_section("daily_memory_context")

        builder.remove_section("memory")
        builder.remove_section("daily_memory_context")
        builder.add_section(build_memory_section(
            builder.language, read_only=self._is_read_only, is_proactive=self._is_proactive,
            daily_content=bool(daily_content),
        ))

    async def _init_memory_manager(self, ctx: AgentCallbackContext) -> None:
        """Initialize the memory index manager.

        Args:
            ctx: Agent callback context.
        """
        agent_id = "default"

        try:
            if hasattr(ctx.agent, "card") and ctx.agent.card:
                agent_id = getattr(ctx.agent.card, "id", "default")

            manager = await init_memory_manager_async(
                workspace=self.workspace,
                agent_id=agent_id,
                embedding_config=self._embedding_config,
                sys_operation=self.sys_operation,
            )

            if manager:
                self._manager_initialized = True
                if self._tool_ctx is not None:
                    self._tool_ctx.manager = manager
                logger.info(
                    f"[MemoryRail] Memory manager initialized: "
                    f"agent_id={agent_id}"
                )
            else:
                logger.warning("[MemoryRail] Memory manager initialization failed")

        except Exception as e:
            logger.error(f"[MemoryRail] Failed to initialize memory manager: {e}")

    async def _load_recent_daily_memory(self) -> Optional[str]:
        """Load today's and yesterday's daily memory files.

        Returns:
            Combined content of recent daily memory files, or None.
        """
        if not self.workspace or not self.sys_operation:
            return None

        memory_dir = self.workspace.get_node_path("memory")
        if not memory_dir:
            return None

        daily_rel = self.workspace.get_directory("daily_memory")
        if not daily_rel:
            return None

        daily_memory_dir = os.path.join(str(memory_dir), daily_rel)
        if not os.path.isdir(daily_memory_dir):
            return None

        beijing_tz = timezone(timedelta(hours=8))
        today = datetime.now(tz=beijing_tz)
        dates = [
            today.strftime("%Y-%m-%d"),
            (today - timedelta(days=1)).strftime("%Y-%m-%d"),
        ]

        parts = []
        for date_str in dates:
            filename = f"{date_str}.md"
            filepath = os.path.join(daily_memory_dir, filename)
            if not os.path.isfile(filepath):
                continue
            try:
                content = ""
                host_read_ok = False
                if sandbox_host_file_is_readable(self.sys_operation, filepath):
                    try:
                        content = (await read_host_text(filepath)).strip()
                        host_read_ok = True
                    except (OSError, UnicodeDecodeError) as exc:
                        logger.warning(
                            "[MemoryRail] host daily memory read failed, "
                            "falling back to sys_operation %s: %s",
                            filename,
                            exc,
                        )
                if not host_read_ok:
                    result = await self.sys_operation.fs().read_file(filepath)
                    if result.data is not None:
                        content = (result.data.content or "").strip()
                if content:
                    parts.append(f"## {date_str}\n\n{content}")
            except Exception as e:
                logger.warning(
                    f"[MemoryRail] Failed to read daily memory "
                    f"{filename}: {e}"
                )

        if not parts:
            return None

        return "\n\n---\n\n".join(parts)

    def _register_memory_tools(self, agent) -> None:
        """Register memory tools to the agent's ability manager.

        Args:
            agent: DeepAgent instance.
        """
        if not hasattr(agent, "ability_manager"):
            logger.warning("[MemoryRail] Agent has no ability_manager")
            return

        try:
            agent_id = getattr(getattr(agent, "card", None), "id", None) or "default"
            language = getattr(self.system_prompt_builder, "language", "cn")

            memory_dir = str(self.workspace.get_node_path("memory") or "") if self.workspace else ""
            settings = create_memory_settings(memory_dir)
            self._tool_ctx = MemoryToolContext(
                workspace=self.workspace,
                settings=settings,
                agent_id=agent_id,
                embedding_config=self._embedding_config,
                sys_operation=self.sys_operation,
                manager=None,
                node_name="memory",
            )

            memory_tools = create_memory_tools(self._tool_ctx, language=language, agent_id=agent_id)

            for tool in memory_tools:
                try:
                    tool_card = getattr(tool, "card", None)
                    if not tool_card:
                        logger.warning("[MemoryRail] Tool has no card")
                        continue

                    result = agent.ability_manager.add_ability(tool_card, tool)
                    if result.added:
                        self._owned_tool_cards[tool_card.name] = tool_card
                        logger.info(f"[MemoryRail] Registered tool: {tool_card.name}")

                except Exception as exc:
                    logger.warning(
                        f"[MemoryRail] Failed to register tool: {exc}"
                    )

        except Exception as e:
            logger.error(f"[MemoryRail] Failed to register memory tools: {e}")


__all__ = [
    "MemoryRail",
]
