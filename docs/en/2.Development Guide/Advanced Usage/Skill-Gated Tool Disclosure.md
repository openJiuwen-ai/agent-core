# Skill-Gated Tool Disclosure

`SkillUseRail` can keep MCP tools or local tools **suspended** until the skill that declares them is activated: the tools stay out of the context (the model cannot see them before reading the skill), and once the skill is activated (`skill_tool` reading its `SKILL.md`), the tools listed under `metadata.include_tools` are disclosed.

## Semantics at a Glance

| Layer | Responsibility |
|---|---|
| `metadata.include_tools` in `SKILL.md` | The **only opt-in switch**: the tool list available once the skill is activated |
| `SkillUseRail(mcp_servers=...)` | Configures MCP servers; disclosed once the `metadata.include_tools` list in `SKILL.md` matches |
| `SkillUseRail(skill_tools=...)` | Configures tool instances or a resolver callback; disclosed once the `metadata.include_tools` list in `SKILL.md` matches |

## Declaring include_tools in SKILL.md

Add `metadata.include_tools` (space- or comma-separated tool names) to the YAML header:

```yaml
---
name: weather-search
description: Supports querying city weather; use when the weather of a specified city is needed
metadata:
  include_tools: get_weather
---

## Core Capabilities
Query city weather, using the `get_weather` tool
```

## Three Configuration Forms

### Default: only `mcp_servers`

```python
skill_rail = SkillUseRail(
    skills_dir=str(skills_dir),
    skill_mode="all",
    mcp_servers=[mcp_server],
)
```

Without `skill_tools` there is no additional candidate cap: after the skill is activated, every `metadata.include_tools` entry that matches an underlying tool name of the owned servers is disclosed (mapped to its `mcp_<server_name>_<tool>` model-facing name). In the example above, activating `weather-search` makes `get_weather` visible to the model.

The ability layer (allowlist) is capped at: the union of all skills' `include_tools` ∩ the server's tool names.

### Form 1: Tool instances

```python
@tool(
    name="get_weather",
    description="Get the weather for a city",
    input_params={
        "type": "object",
        "properties": {
            "city": {
                "type": "string",
                "description": "city name"
            }
        },
        "required": ["city"]
    }
)

def get_weather(city: str) -> str:
    """Get weather for a given city."""
    return f"It's always sunny in {city}!"


@tool(
    name="get_time",
    description="Get the current time",
    input_params={
        "type": "object",
        "properties": {
            "timezone": {
                "type": "string",
                "description": "timezone, e.g., UTC"
            }
        },
        "required": ["timezone"]
    }
)

def get_time(timezone: str = "UTC") -> str:
    """Get the current time in the given timezone."""
    from datetime import datetime

    return datetime.now().strftime(f"%Y-%m-%d %H:%M:%S ({timezone})")


skill_rail = SkillUseRail(
    skills_dir=str(skills_dir),
    skill_mode="all",
    skill_tools=[get_weather, get_time],
)
```

### Form 2: Resolver callback

```python
async def resolve_skill_tools(tool_name: str, session) -> list:
    pool = await skill_rail.get_skill_mcp_tools(session)
    return [t for t in pool if t.card.name == tool_name]

skill_rail = SkillUseRail(
    skills_dir=str(skills_dir),
    skill_mode="all",
    mcp_servers=[mcp_server],
    skill_tools=resolve_skill_tools,
)
```

## Full Example

See the repository's `examples/` and the unit tests at `tests/unit_tests/harness/rails/skills/test_skill_tool_disclosure.py` (they verify the whole disclose/filter/revoke chain without a real MCP server or model).
