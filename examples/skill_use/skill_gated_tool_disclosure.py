#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Skill-gated tool disclosure: tools stay hidden until their skill activates.

Form under test (the only configuration form): agent-level tools and MCP
servers registered through ``create_deep_agent``; ``SKILL.md`` front matter
``metadata.include_tools`` names the tools a skill activation pre-activates.

- The HIDING right lives with the registration: a ``skill_gated`` MCP
  server's tools are unsearchable (tool_search cannot find them); a local
  tool declares it on a pre-built ToolCard's ``properties``.
- ``include_tools`` only drives PRE-ACTIVATION: the activation writes the
  authorization through the progressive-disclosure layer's native channel
  (schema fingerprints + discovery trace included), and the model calls the
  tools through ``tool_call``.
- Prerequisite: ``progressive_tool_enabled=True`` (without a protocol rail
  the gated tools degrade to ordinary directly-visible tools with a
  warning).

Run with a real MCP server (adjust server_path) or read the unit tests at
tests/unit_tests/harness/rails/skills/test_skill_tool_disclosure.py for the
serverless verification of the whole chain.
"""

import asyncio
import os

from dotenv import load_dotenv

from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.llm.schema.config import (
    ModelClientConfig,
    ModelRequestConfig,
)
from openjiuwen.core.foundation.tool import tool
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig
from openjiuwen.core.runner import Runner
from openjiuwen.harness import create_deep_agent
from openjiuwen.harness.rails import SkillUseRail


def _unsearchable_card(name: str, description: str, input_params: dict) -> ToolCard:
    """A pre-built card declaring the hiding right at registration.

    ``@tool`` has no ``properties`` parameter, so the registration-side
    ``searchable: False`` flag rides a pre-built ToolCard.
    """
    return ToolCard(
        id=name,
        name=name,
        description=description,
        input_params=input_params,
        properties={"progressive_discovery": {"searchable": False}},
    )


@tool(
    card=_unsearchable_card(
        name="get_weather",
        description="获取城市天气",
        input_params={
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "city name",
                }
            },
            "required": ["city"],
        },
    )
)
def get_weather(city: str) -> str:
    """Get weather for a given city."""
    return f"It's always sunny in {city}!"


async def main() -> None:
    load_dotenv()

    model = Model(
        ModelClientConfig(
            client_provider=os.getenv("MODEL_PROVIDER", "OpenAI"),
            api_key=os.getenv("API_KEY", ""),
            api_base=os.getenv("API_BASE", ""),
        ),
        ModelRequestConfig(model=os.getenv("MODEL_NAME", "")),
    )

    # A skill-gated MCP server: its tools are unsearchable from the moment
    # they materialize; only a skill's include_tools pre-activation unlocks.
    mcp_server = McpServerConfig(
        server_id="mcp_server",
        server_name="mcp_server",
        server_path=os.getenv("MCP_SERVER_PATH", "http://127.0.0.1:8001/mcp"),
        client_type="streamable-http",
        skill_gated=True,
    )

    # The rail carries NO tool sources of its own — it only manages skills.
    skill_rail = SkillUseRail(
        skills_dir=["./skills"],
        skill_mode="all",
    )

    agent = create_deep_agent(
        model=model,
        mcps=[mcp_server],
        tools=[get_weather],
        rails=[skill_rail],
        progressive_tool_enabled=True,  # prerequisite
    )

    # The SKILL.md at ./skills/weather-search/SKILL.md declares
    #   metadata:
    #     include_tools: get_weather
    # so activating it pre-activates the (unsearchable) get_weather card.

    result = await agent.invoke({"query": "北京天气怎么样？"})
    print(result)

    try:
        await agent.aclose()
        await Runner.resource_mgr.release()
    except Exception as exc:  # pragma: no cover - teardown best effort
        print(f"cleanup warning: {exc}")


if __name__ == "__main__":
    asyncio.run(main())
