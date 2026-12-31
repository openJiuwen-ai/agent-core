#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Mount a Streamable HTTP MCP server into a ReActAgent with an explicit tool allowlist.

Mirrors ``stdio/client_as_react_agent.py`` for the Streamable HTTP transport:

1. register the Streamable HTTP server with ``Runner.resource_mgr``;
2. add the same ``McpServerConfig`` to the agent's ability manager;
3. restrict model-facing tools with ``set_mcp_tool_allowlist``;
4. let ``ReActAgent`` discover and call only the allowlisted tools.

Run against the local ``server.py`` (start ``python server.py`` first) without an LLM:

    python client_as_react_agent.py --check

Or validate against a remote Streamable HTTP MCP server (for example the public
battle.training endpoint, which exposes arena tools without authentication at the time
of writing):

    python client_as_react_agent.py \
        --url https://api.battle.training/mcp \
        --server-name battle-training \
        --allow list_seasons,get_rules \
        --check

Security note: tool descriptions and outputs from any third-party remote MCP server are
untrusted LLM input. Keep ``--allow`` restricted to read-only tools when connecting to
external endpoints.

Run a real turn (OpenAI-compatible endpoint):

    MODEL_PROVIDER=openai API_KEY=... API_BASE=... MODEL_NAME=... \
        python client_as_react_agent.py
"""

from __future__ import annotations

import argparse
import asyncio
import os

from dotenv import load_dotenv
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig

DEFAULT_SERVER_URL = os.getenv("MCP_SERVER_URL", "http://127.0.0.1:3002/mcp")
DEFAULT_SERVER_NAME = os.getenv("MCP_SERVER_NAME", "notes-streamable-http-server")
DEFAULT_ALLOWED_TOOLS = ("list_notes", "get_note")


def parse_allowlist(raw: str) -> tuple[str, ...]:
    tools = tuple(item.strip() for item in raw.split(",") if item.strip())
    if not tools:
        raise ValueError("Allowlist must contain at least one tool name.")
    return tools


def build_server_config(server_url: str, server_name: str) -> McpServerConfig:
    """Describe a local or remote Streamable HTTP MCP server."""
    return McpServerConfig(
        server_id=server_name,
        server_name=server_name,
        server_path=server_url,
        client_type="streamable-http",
    )


def build_agent(server_name: str) -> ReActAgent:
    agent = ReActAgent(
        card=AgentCard(
            name="mcp-streamable-http-react-agent",
            description=f"ReAct agent with a mounted Streamable HTTP MCP server ({server_name})",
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


async def mount_server(
    agent: ReActAgent,
    server_config: McpServerConfig,
    allowed_tools: tuple[str, ...],
) -> list[str]:
    """Register the Streamable HTTP server once, then expose only the allowlisted tools."""
    result = await Runner.resource_mgr.add_mcp_server(
        server_config,
        tag=["example", "mcp-streamable-http"],
    )
    if result.is_err():
        raise RuntimeError(f"Failed to register MCP server: {result.msg()}")

    agent.ability_manager.add(server_config)
    agent.ability_manager.set_mcp_tool_allowlist(server_config, allowed_tools)

    tool_infos = await agent.ability_manager.list_tool_info()
    return sorted(info.name for info in tool_infos)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=DEFAULT_SERVER_URL,
        help="Streamable HTTP MCP endpoint URL (defaults to MCP_SERVER_URL or http://127.0.0.1:3002/mcp).",
    )
    parser.add_argument(
        "--server-name",
        default=DEFAULT_SERVER_NAME,
        help="Logical server name / ID used for tool prefixing.",
    )
    parser.add_argument(
        "--allow",
        default=",".join(DEFAULT_ALLOWED_TOOLS),
        help="Comma-separated list of MCP tool names exposed to ReActAgent.",
    )
    parser.add_argument(
        "--query",
        default="List the available notes and summarize them.",
        help="User query when running a live LLM turn (ignored with --check).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate mounting and allowlist enforcement without calling an LLM.",
    )
    return parser.parse_args()


async def main() -> None:
    args = _parse_args()
    allowed_tools = parse_allowlist(args.allow)
    load_dotenv()

    await Runner.start()
    server_config = build_server_config(args.url, args.server_name)
    agent = build_agent(args.server_name)
    try:
        mounted = await mount_server(agent, server_config, allowed_tools)
        expected = {f"mcp_{args.server_name}_{name}" for name in allowed_tools}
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
                "query": args.query,
                "conversation_id": "mcp-streamable-http-react-agent",
            },
        )
        logger.info(result)
    finally:
        await Runner.resource_mgr.remove_mcp_server(server_id=args.server_name)
        await Runner.stop()


if __name__ == "__main__":
    asyncio.run(main())
