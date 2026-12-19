#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Mount a stdio MCP server into a ReActAgent with an explicit tool allowlist.

Unlike ``client_as_tool.py`` (which invokes ``MCPTool`` directly), this example
shows the agent-facing path:

1. register the stdio server with ``Runner.resource_mgr``;
2. add the same ``McpServerConfig`` to the agent's ability manager;
3. restrict the model-facing tools with ``set_mcp_tool_allowlist``;
4. let ``ReActAgent`` discover and call them through its normal tool loop.

Run without a model to validate the mounting and allowlist:

    python client_as_react_agent.py --check

Run a real turn (OpenAI-compatible endpoint):

    MODEL_PROVIDER=openai API_KEY=... API_BASE=... MODEL_NAME=... \
        python client_as_react_agent.py
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig

SERVER_SCRIPT = str(Path(__file__).parent / "server.py")
SERVER_NAME = "text-processor-stdio-server"
SERVER_ID = "text-processor-stdio-server"
ALLOWED_TOOLS = ("word_count", "char_count")


def build_server_config() -> McpServerConfig:
    """Describe the stdio subprocess; no separate server needs to be started."""
    return McpServerConfig(
        server_id=SERVER_ID,
        server_name=SERVER_NAME,
        server_path="",
        client_type="stdio",
        params={
            "command": sys.executable,
            "args": [SERVER_SCRIPT],
            "cwd": str(Path(__file__).parent),
            "encoding_error_handler": "strict",
        },
    )


def build_agent() -> ReActAgent:
    agent = ReActAgent(
        card=AgentCard(
            name="mcp-react-agent",
            description="ReAct agent with a mounted stdio MCP server",
        )
    )
    config = (
        ReActAgentConfig()
        .configure_model_client(
            provider=os.getenv("MODEL_PROVIDER", "OpenAI"),
            api_key=os.getenv("API_KEY", "not-needed-for-check"),
            api_base=os.getenv("API_BASE", "https://example.invalid/v1"),
            model_name=os.getenv("MODEL_NAME", "gpt-4o-mini"),
            verify_ssl=os.getenv("LLM_SSL_VERIFY", "True"),
        )
        .configure_prompt_template(
            [
                {
                    "role": "system",
                    "content": "Use the available MCP tools when they help answer the question.",
                }
            ]
        )
        .configure_max_iterations(4)
    )
    agent.configure(config)
    return agent


async def mount_server(agent: ReActAgent, server_config: McpServerConfig) -> list[str]:
    """Register the server once, then expose only the allowlisted tools to the agent."""
    result = await Runner.resource_mgr.add_mcp_server(server_config, tag=["example", "mcp-stdio"])
    if result.is_err():
        raise RuntimeError(f"Failed to register MCP server: {result.msg()}")

    agent.ability_manager.add(server_config)
    agent.ability_manager.set_mcp_tool_allowlist(server_config, ALLOWED_TOOLS)

    tool_infos = await agent.ability_manager.list_tool_info()
    return sorted(info.name for info in tool_infos)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate mounting without calling an LLM")
    args = parser.parse_args()
    load_dotenv()

    await Runner.start()
    server_config = build_server_config()
    agent = build_agent()
    try:
        mounted = await mount_server(agent, server_config)
        expected = {f"mcp_{SERVER_NAME}_{name}" for name in ALLOWED_TOOLS}
        if not expected.issubset(set(mounted)):
            raise RuntimeError(f"MCP tools not mounted as expected: {mounted}")
        if any(name not in expected for name in mounted):
            raise RuntimeError(f"allowlist leaked tools outside {sorted(expected)}: {mounted}")
        logger.info(f"Mounted MCP tools: {mounted}")

        if args.check:
            return

        result = await Runner.run_agent(
            agent=agent,
            inputs={
                "query": "Use word_count and char_count on 'one two three'.",
                "conversation_id": "mcp-stdio-react-agent",
            },
        )
        logger.info(result)
    finally:
        await Runner.resource_mgr.remove_mcp_server(server_id=SERVER_ID)
        await Runner.stop()


if __name__ == "__main__":
    asyncio.run(main())
