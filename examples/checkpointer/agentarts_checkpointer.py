# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentArts Memory Checkpointer 示例：关闭实例后在同一进程中重建并恢复会话

演示 ``type="agentarts-memory"`` 后端：
  1. 显式 import 注册 provider（不被 CheckpointerFactory 自动加载）
  2. 用凭据创建 checkpointer，分两步写入一轮含工具调用的对话
  3. 同进程内 close 旧实例后新建实例（独立 HTTP 客户端 + 从远端全量重放），
     仅凭 session_id + 凭据恢复——验证与"进程重建"相同的远端恢复路径
  4. 可选开启记忆提取（extract_enabled）：投影行参与平台提取

运行前置（真实凭据；无凭据时本示例退出）：
  export AGENTARTS_MEMORY_SPACE_ID=...
  export HUAWEICLOUD_SDK_MEMORY_API_KEY=...   # 或旧名 AGENTARTS_MEMORY_API_KEY 回退
  python examples/checkpointer/agentarts_checkpointer.py
"""

import asyncio
import os

import openjiuwen.extensions.checkpointer.agentarts  # noqa: F401 注册 provider
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, ToolMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.session.checkpointer.checkpointer import CheckpointerConfig, CheckpointerFactory
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession

SPACE_ID = os.getenv("AGENTARTS_MEMORY_SPACE_ID", "")
# SDK 原生名非空优先；为空时回退旧名 AGENTARTS_MEMORY_API_KEY（与 Swarm 接线一致）
API_KEY = os.getenv("HUAWEICLOUD_SDK_MEMORY_API_KEY", "").strip() or os.getenv("AGENTARTS_MEMORY_API_KEY", "").strip()
BASE_URL = os.getenv("AGENTARTS_MEMORY_DATA_ENDPOINT", "https://memory.cn-southwest-2.huaweicloud-agentarts.com")
SESSION_ID = "agentarts-example-01"


def _session() -> AgentSession:
    session = AgentSession(session_id=SESSION_ID, config=Config())
    session.agent_id = lambda: "example-agent"
    return session


def _set_messages(session: AgentSession, messages) -> None:
    session.state().update_global({"context": {"cid": {"messages": list(messages), "offload_messages": {}}}})


async def main() -> None:
    if not SPACE_ID or not API_KEY:
        print("缺少 AGENTARTS_MEMORY_SPACE_ID / 凭据（HUAWEICLOUD_SDK_MEMORY_API_KEY 或旧名 AGENTARTS_MEMORY_API_KEY），跳过真实示例")
        return

    conf = {
        "base_url": BASE_URL,
        "space_id": SPACE_ID,
        "api_key": API_KEY,
        "extract_enabled": True,  # 投影行参与记忆提取（默认关闭）
    }

    # 写入实例：生命周期与恢复实例完全独立
    writer = await CheckpointerFactory.create(CheckpointerConfig(type="agentarts-memory", conf=conf))
    session = _session()
    await writer.pre_agent_execute(session, None)
    writer.begin_agent_steps(session)
    call = ToolCall(id="call-1", type="function", name="search", arguments='{"q": "agentarts"}')
    _set_messages(session, [UserMessage(content="帮我搜索 agentarts"), AssistantMessage(content="查询中", tool_calls=[call])])
    await writer.save_agent_step(session, 0, query="帮我搜索 agentarts")
    _set_messages(session, [
        UserMessage(content="帮我搜索 agentarts"), AssistantMessage(content="查询中", tool_calls=[call]),
        ToolMessage(content="结果：...", tool_call_id="call-1"),
        AssistantMessage(content="完成"),
    ])
    await writer.save_agent_step(session, 1, query="帮我搜索 agentarts")
    await writer.end_agent_steps(session, interrupted=False)
    await writer.close()

    # 恢复实例：close 后重建（独立客户端，从远端重放恢复，不依赖内存状态）
    reader = await CheckpointerFactory.create(CheckpointerConfig(type="agentarts-memory", conf=conf))
    restored = _session()
    await reader.pre_agent_execute(restored, None)
    context = (restored.state().get_global("context") or {}).get("cid", {})
    contents = [m.content for m in context.get("messages", [])]
    print("恢复的消息序列:", contents)
    assert contents == ["帮我搜索 agentarts", "查询中", "结果：...", "完成"]
    await reader.close()
    print("同进程重建实例后恢复成功（远端 Session 即原始 session_id）")


if __name__ == "__main__":
    asyncio.run(main())
