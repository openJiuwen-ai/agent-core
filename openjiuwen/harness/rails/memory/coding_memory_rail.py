# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Coding Memory Rail - 面向 Coding Agent 场景的记忆 Rail.

与 personal MemoryRail 并行，通过 memory.scenario 配置切换。
- 记忆类型: user / feedback / project / reference
- 存储格式: 独立 .md 文件 + frontmatter 元数据
- 检索方式: 向量 + BM25 混合检索，每个 user turn 自动召回 top5
- 工具集: coding_memory_read / coding_memory_write / coding_memory_edit
"""

import os
import asyncio
from typing import Dict, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.memory.lite.coding_memory_tool_context import CodingMemoryToolContext
from openjiuwen.core.memory.lite.config import create_memory_settings
from openjiuwen.core.memory.lite.dpapi_storage import (
    coding_memory_storage_root,
    is_dpapi_enabled,
    protected_markdown_to_logical_path,
    read_protected_markdown,
)
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    InvokeInputs,
)
from openjiuwen.core.foundation.store.base_embedding import EmbeddingConfig
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.prompts.sections.coding_memory import (
    build_coding_memory_section,
)
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PromptAttachmentManager,
    PromptAttachmentKind,
)
from openjiuwen.core.memory.lite.coding_memory_tools import (
    init_memory_manager_async,
)
from openjiuwen.core.memory.lite.frontmatter import parse_frontmatter, _extract_body
from openjiuwen.core.memory.lite.manager import MemoryIndexManager
from openjiuwen.harness.tools.coding_memory import create_coding_memory_tools


class CodingMemoryRail(DeepAgentRail):
    """Coding Agent 专用记忆 Rail.
    
    特性:
    1. 自动召回: 每个 user turn 启动预取任务，非阻塞
    2. 互斥注入: 有召回结果 → 注入 top5 全文; 无结果 → 降级注入 MEMORY.md 索引
    3. 数据隔离: coding_memory/ 目录与 personal memory/ 完全隔离
    """
    
    priority = 80  # 与 MemoryRail 相同优先级
    
    # 召回限制
    MAX_RECALL_RESULTS = 5          # 最多召回 5 条记忆
    MAX_RECALL_TOTAL_BYTES = 10240  # 召回内容总大小上限 10KB
    
    def __init__(
        self,
        coding_memory_dir: str,
        embedding_config: "EmbeddingConfig",
        language: str = "cn",
    ):
        """初始化 CodingMemoryRail.
        
        Args:
            coding_memory_dir: coding_memory 目录路径
            embedding_config: 嵌入模型配置
            language: 语言 ("cn" | "en")
        """
        super().__init__()
        self._coding_memory_dir = coding_memory_dir
        self._embedding_config = embedding_config
        self._language = language
        
        # MemoryIndexManager 相关
        self._manager: Optional[MemoryIndexManager] = None
        self._manager_initialized = False
        
        # 召回状态
        self._recalled_content: Optional[str] = None
        self._total_memories: int = 0
        self._prefetch_task: Optional[asyncio.Task] = None
        
        # 工具管理
        # Abilities this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key, while
        # the card identity tells uninit whether this rail is still the owner or
        # another rail has since taken the name over.
        self._owned_tool_cards: Dict[str, ToolCard] = {}
        
        # SystemPromptBuilder 引用
        self.system_prompt_builder = None
        self.attachment_manager = None
        self._tool_ctx: CodingMemoryToolContext | None = None
    
    def init(self, agent) -> None:
        """初始化 Rail，注册工具.
        
        Args:
            agent: DeepAgent 实例
        """
        super().init(agent)
        
        # 获取 system_prompt_builder
        self.system_prompt_builder = getattr(agent, "system_prompt_builder", None)
        attachment_manager = getattr(agent, "prompt_attachment_manager", None)
        self.attachment_manager = (
            attachment_manager
            if isinstance(attachment_manager, PromptAttachmentManager)
            else None
        )
        
        # 保存 agent_id
        agent_id = getattr(getattr(agent, "card", None), "id", None)
        self._agent_id = agent_id
        
        # 注册工具（参考 MemoryRail 的工具注册方式）
        self._register_coding_memory_tools(agent)
    
    def uninit(self, agent) -> None:
        """清理 Rail，注销工具.
        
        Args:
            agent: DeepAgent 实例
        """
        # 注销工具（参考 MemoryRail 的清理方式）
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
                        f"[CodingMemoryRail] Failed to remove tool '{tool_name}' "
                        f"from ability_manager: {exc}"
                    )

        self._owned_tool_cards.clear()
        self._manager_initialized = False
        self._tool_ctx = None
        
        # 从 system_prompt_builder 移除 memory section
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section("memory")
            self.system_prompt_builder = None
        self.attachment_manager = None
    
    def _register_coding_memory_tools(self, agent) -> None:
        """注册 Coding Memory 工具到 agent.
        
        参考 MemoryRail 的工具注册方式，使用 ability_manager 和 Runner.resource_mgr。
        
        Args:
            agent: DeepAgent 实例
        """
        if not hasattr(agent, "ability_manager"):
            logger.warning("[CodingMemoryRail] Agent has no ability_manager")
            return
        
        try:
            agent_id = getattr(getattr(agent, "card", None), "id", None) or "default"
            language = getattr(self.system_prompt_builder, "language", "cn")

            memory_dir = str(self.workspace.get_node_path("memory") or "") if self.workspace else ""
            settings = create_memory_settings(memory_dir)
            self._tool_ctx = CodingMemoryToolContext(
                workspace=self.workspace,
                settings=settings,
                agent_id=agent_id,
                embedding_config=self._embedding_config,
                sys_operation=self.sys_operation,
                coding_memory_dir="coding_memory",
                manager=None,
                node_name="coding_memory",
            )

            memory_tools = create_coding_memory_tools(self._tool_ctx, language=language, agent_id=agent_id)

            # create_coding_memory_tools overwrites ctx.coding_memory_dir with
            # workspace.get_node_path(), which may point to the project directory
            # instead of the agent's designated data workspace.  Restore the
            # absolute path that was passed at construction time so tools write
            # to the correct directory.
            if self._tool_ctx and self._coding_memory_dir:
                self._tool_ctx.coding_memory_dir = self._coding_memory_dir
            
            for tool in memory_tools:
                try:
                    tool_card = getattr(tool, "card", None)
                    if not tool_card:
                        logger.warning(f"[CodingMemoryRail] Tool {tool.__name__} has no card")
                        continue
                    
                    # 经 ability_manager 统一注册工具能力（card + 资源），
                    # 按 stateless 决定 id 是否限定 agent。
                    result = agent.ability_manager.add_ability(tool_card, tool)
                    if result.added:
                        self._owned_tool_cards[tool_card.name] = tool_card
                        logger.info(f"[CodingMemoryRail] Registered tool: {tool_card.name}")
                
                except Exception as exc:
                    logger.warning(
                        f"[CodingMemoryRail] Failed to register tool {tool.__name__}: {exc}"
                    )
        
        except Exception as e:
            logger.error(f"[CodingMemoryRail] Failed to register coding memory tools: {e}")
    
    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Invoke 开始前调用.
        
        1. 初始化 MemoryIndexManager（首次）
        2. 启动预取任务（非阻塞）
        
        Args:
            ctx: AgentCallbackContext
        """
        # 初始化 Coding Memory Manager（首次）
        if not self._manager_initialized:
            await self._init_coding_memory_manager(ctx)
            self._manager_initialized = True
        
        # 重置召回状态
        self._recalled_content = None
        self._prefetch_task = None
        
        # 检查是否为只读模式（cron/heartbeat）
        is_read_only = isinstance(ctx.inputs, InvokeInputs) and (
            ctx.inputs.is_cron() or ctx.inputs.is_heartbeat()
        )
        
        # 启动预取任务（非阻塞，与主流程并行）
        if not is_read_only and self._manager:
            query = self._extract_last_user_query(ctx)
            if query:
                self._prefetch_task = asyncio.create_task(
                    self._auto_recall(query)
                )
    
    async def _init_coding_memory_manager(self, ctx: AgentCallbackContext) -> None:
        """初始化 Coding Memory Index Manager.

        参考 MemoryRail 的 _init_memory_manager 实现。

        Args:
            ctx: Agent callback context.
        """
        agent_id = "default"

        try:
            if hasattr(ctx.agent, "card") and ctx.agent.card:
                agent_id = getattr(ctx.agent.card, "id", "default")

            # 获取 LLM 实例
            llm = None
            get_llm_func = getattr(ctx.agent, "_get_llm", None)
            if get_llm_func is not None:
                try:
                    llm = get_llm_func()
                except ValueError:
                    llm = None

            manager = await init_memory_manager_async(
                workspace=self.workspace,
                agent_id=agent_id,
                embedding_config=self._embedding_config,
                sys_operation=self.sys_operation,
                llm=llm,
            )

            if manager:
                self._manager = manager
                self._manager_initialized = True
                if self._tool_ctx is not None:
                    self._tool_ctx.manager = manager
                logger.info(
                    f"[CodingMemoryRail] Coding memory manager initialized: "
                    f"agent_id={agent_id}, dir={self._coding_memory_dir}"
                )
            else:
                logger.warning("[CodingMemoryRail] Coding memory manager initialization failed")

        except Exception as e:
            logger.error(f"[CodingMemoryRail] Failed to initialize coding memory manager: {e}")
    
    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Model Call 前调用.
        
        1. 注入行为指令 prompt
        2. 非阻塞检查预取任务结果
        3. 互斥注入: 有召回结果 → 注入全文; 无结果 → 降级注入索引
        
        Args:
            ctx: AgentCallbackContext
        """
        if self.system_prompt_builder is None:
            return
        
        # 移除旧的 memory section
        self.system_prompt_builder.remove_section("memory")
        
        lang = self.system_prompt_builder.language
        
        # 检查只读模式
        is_read_only = isinstance(ctx.inputs, InvokeInputs) and (
            ctx.inputs.is_cron() or ctx.inputs.is_heartbeat()
        )
        
        # 构建基础 section（行为指令）
        section = build_coding_memory_section(
            language=lang,
            read_only=is_read_only,
            memory_dir=self._coding_memory_dir,
        )
        
        # 只读模式: 仅注入 MEMORY.md 索引
        if is_read_only:
            index = await self._read_memory_index()
            if index:
                header = "## 当前记忆索引\n\n" if lang == "cn" else "## Current memory index\n\n"
                await self._upsert_dynamic_memory_attachment(ctx, header + index)
            else:
                await self._clear_dynamic_memory_attachment(ctx)
            self.system_prompt_builder.add_section(section)
            return
        
        # 非阻塞检查预取结果
        if self._prefetch_task is not None and self._recalled_content is None:
            if self._prefetch_task.done():
                try:
                    self._recalled_content, self._total_memories = self._prefetch_task.result()
                except Exception:
                    self._recalled_content = None
                self._prefetch_task = None
            # 如果未完成，本次降级，下次 model call 再检查
        
        # 互斥注入: 召回结果 vs 索引
        if self._recalled_content:
            # 有召回结果 → 注入全文
            header = "## 已加载的相关记忆\n\n" if lang == "cn" else "## Loaded relevant memories\n\n"
            footer = (
                f"\n\n（共 {self._total_memories} 条记忆，用 coding_memory_read 读取其他。）"
                if lang == "cn" else
                f"\n\n({self._total_memories} total. Use coding_memory_read for others.)"
            )
            await self._upsert_dynamic_memory_attachment(
                ctx,
                header + self._recalled_content + footer,
            )
        else:
            # 无召回结果 → 降级注入索引
            index = await self._read_memory_index()
            if index:
                header = "## 当前记忆索引\n\n" if lang == "cn" else "## Current memory index\n\n"
                await self._upsert_dynamic_memory_attachment(ctx, header + index)
            else:
                await self._clear_dynamic_memory_attachment(ctx)
        
        self.system_prompt_builder.add_section(section)

    async def _upsert_dynamic_memory_attachment(
        self,
        ctx: AgentCallbackContext,
        content: str,
    ) -> None:
        if self.attachment_manager is None:
            return
        writer = self.attachment_manager.bind_context(ctx)
        try:
            await writer.add_section(
                section="coding_memory_context",
                content=content,
                kind=PromptAttachmentKind.MEMORY,
                source="agent_core.coding_memory_rail",
                priority=85,
                content_kind="text/markdown",
            )
        except ValueError as exc:
            logger.warning("[CodingMemoryRail] skip memory attachment: %s", exc)

    async def _clear_dynamic_memory_attachment(self, ctx: AgentCallbackContext) -> None:
        if self.attachment_manager is None:
            return
        writer = self.attachment_manager.bind_context(ctx)
        try:
            await writer.clear_section("coding_memory_context")
        except ValueError:
            return

    async def _auto_recall(self, query: str) -> tuple[Optional[str], int]:
        """自动召回相关记忆.

        只注入 body（不含 frontmatter），避免浪费 token。
        标题附加时间标注辅助模型判断记忆时效性。

        Args:
            query: 用户查询文本

        Returns:
            (召回内容, 总记忆数)
        """
        if not self._manager:
            return None, 0

        # 执行混合检索（opts 参数方式）
        opts = {
            "max_results": self.MAX_RECALL_RESULTS,
        }
        results = await self._manager.search(query, opts=opts)

        # 统计总记忆数
        total = await self._count_memory_files(self._coding_memory_dir)

        if not results:
            return None, total

        # 组装召回内容
        parts = []
        total_bytes = 0

        for r in results:
            # 跳过 MEMORY.md 本身
            if r.get("path") == "MEMORY.md":
                continue

            # 读取文件内容
            r_path = r.get("path", "")
            content = await self._read_file_safe(
                os.path.join(self._coding_memory_dir, r_path)
            )
            if not content:
                continue

            # 提取 body（不含 frontmatter），避免注入时重复浪费 token
            fm = parse_frontmatter(content)
            body = _extract_body(content)
            if not body:
                continue

            body_bytes = len(body.encode("utf-8"))

            # 检查大小限制
            if total_bytes + body_bytes > self.MAX_RECALL_TOTAL_BYTES:
                remaining = self.MAX_RECALL_TOTAL_BYTES - total_bytes
                if remaining > 200:  # 至少保留 200 字节才截断
                    body = body[:remaining] + "\n\n... (truncated)"
                    title = fm.get("name", r_path) if fm else r_path
                    date_tag = ""
                    if fm:
                        updated = fm.get("updated_at") or fm.get("created_at") or ""
                        if updated:
                            date_tag = f" (updated: {updated})"
                    parts.append(f"### {title} [{r_path}]{date_tag}\n\n{body}")
                break

            # 正常添加
            title = fm.get("name", r_path) if fm else r_path
            date_tag = ""
            if fm:
                updated = fm.get("updated_at") or fm.get("created_at") or ""
                if updated:
                    date_tag = f" (updated: {updated})"

            parts.append(f"### {title} [{r_path}]{date_tag}\n\n{body}")
            total_bytes += body_bytes

        if not parts:
            return None, total

        return "\n\n---\n\n".join(parts), total
    
    def _secure_storage_enabled(self) -> bool:
        return is_dpapi_enabled(self._tool_ctx.settings if self._tool_ctx else None)

    def _storage_root(self) -> str:
        return coding_memory_storage_root(
            str(self.workspace.root_path), self._coding_memory_dir
        )

    async def _read_memory_index(self) -> str:
        """读取 MEMORY.md 索引文件.
        
        Returns:
            索引内容，文件不存在返回空字符串
        """
        if not self.sys_operation and not self._secure_storage_enabled():
            return ""
        try:
            index_path = os.path.join(self._coding_memory_dir, "MEMORY.md")
            if self._secure_storage_enabled():
                content = read_protected_markdown(index_path, self._storage_root())
            else:
                result = await self.sys_operation.fs().read_file(index_path)
                content = result.data.content if result and hasattr(result, 'data') and result.data else ""
            return "\n".join(content.split("\n")[:200]).strip()
        except Exception:
            return ""
    
    def _extract_last_user_query(self, ctx) -> Optional[str]:
        """从上下文中提取最后一条用户消息.
        
        Args:
            ctx: AgentCallbackContext
            
        Returns:
            用户查询文本，不存在返回 None
        """
        messages = getattr(ctx.inputs, "messages", None) or []
        
        for msg in reversed(messages):
            if hasattr(msg, "role") and msg.role == "user":
                content = msg.content
                
                if isinstance(content, str):
                    return content
                
                if isinstance(content, list):
                    # 处理多模态内容
                    texts = [
                        p.get("text", "")
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    return " ".join(texts) if texts else None
        
        return None
    
    async def _read_file_safe(self, filepath: str) -> str:
        """安全读取文件.
        
        Args:
            filepath: 文件路径
            
        Returns:
            文件内容，失败返回空字符串
        """
        if not self.sys_operation and not self._secure_storage_enabled():
            return ""
        try:
            if self._secure_storage_enabled():
                return read_protected_markdown(filepath, self._storage_root())
            result = await self.sys_operation.fs().read_file(filepath)
            if result and hasattr(result, 'data') and result.data:
                return result.data.content
            return ""
        except Exception:
            return ""
    
    async def _count_memory_files(self, memory_dir: str) -> int:
        """统计目录下的 .md 记忆文件数（排除 MEMORY.md）.
        
        Args:
            memory_dir: 记忆目录
            
        Returns:
            文件数量
        """
        if not self.sys_operation and not self._secure_storage_enabled():
            return 0
        try:
            if self._secure_storage_enabled():
                if not os.path.isdir(memory_dir):
                    return 0
                logical_names = set()
                for filename in os.listdir(memory_dir):
                    logical_name = protected_markdown_to_logical_path(filename)
                    if not logical_name:
                        continue
                    if logical_name.casefold() == "memory.md":
                        continue
                    logical_names.add(logical_name)
                return len(logical_names)
            result = await self.sys_operation.fs().list_files(
                memory_dir,
                recursive=False
            )
            if result and hasattr(result, 'data') and result.data:
                count = 0
                for f in result.data.list_items:
                    if f.is_directory:
                        continue
                    if not f.name.lower().endswith(".md"):
                        continue
                    if f.name.casefold() == "memory.md":
                        continue
                    count += 1
                return count
            return 0
        except Exception:
            return 0


__all__ = [
    "CodingMemoryRail",
]
