# Skill-Gated Tool Disclosure

`SkillUseRail` can keep tools **suspended** until the skill that declares them is activated. Two orthogonal switches:

- **Hiding** (unsearchable): declared by the **registration** — `McpServerConfig(skill_gated=True)` keeps that server's tools out of the `tool_search` catalog; a local tool declares it on a pre-built `ToolCard`'s `properties`
- **Pre-activation** (unlock): the `SKILL.md` front matter `metadata.include_tools` lists the names — once the skill is activated (`skill_tool` reading its `SKILL.md`), the list is **pre-activated** through the progressive-disclosure layer's (`ProgressiveToolRail`'s) native session channel (including the schema-fingerprint drift guard and the discovery trace); the tools' calling schemas ride the skill activation result, and the model invokes them through `tool_call`. `skill_complete` revokes them (the user's own `tool_search` discoveries are untouched)

**Prerequisite**: this mechanism depends on the progressive-disclosure layer — enable `progressive_tool_enabled=True`; without it, gated tools degrade to ordinary directly-visible tools.

## Semantics at a Glance

| Layer | Responsibility |
|---|---|
| `metadata.include_tools` in `SKILL.md` | The **pre-activation list**: the tools an activation unlocks |
| Registration-side declaration (`skill_gated` / `ToolCard.properties`) | The **hiding right**: whether the tool is invisible to `tool_search` — it lives with the card, so SKILL.md edits can never strand it |
| Progressive-disclosure layer (`ProgressiveToolRail`) | Sole owner of `tool_call`: pre-activation authorization, drift guard, permission approval and tracing are all native |
| `create_deep_agent(tools=..., mcps=...)` | Agent-level tools / MCP servers |
| `SkillUseRail` | Skills only: scans `SKILL.md`, drives the activation/revocation lifecycle — carries no tool sources, never mutates card properties |

## Declaring include_tools in SKILL.md

Add `metadata.include_tools` (space- or comma-separated tool names) to the YAML header. Write the **registered name**: the card name for local tools, the **bare underlying name** for MCP tools (without the `mcp_<server>_<tool>` prefix — the framework maps it); the full prefixed name also works for exact targeting (prefer it when several MCP servers expose the same bare name — a bare multi-hit logs a warning and takes the first):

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

## Configuration Form

### MCP server: `skill_gated=True`

```python
mcp_server = McpServerConfig(
    server_id="mcp_server",
    server_name="mcp_server",
    server_path="http://127.0.0.1:8001/mcp",
    client_type="streamable-http",
    skill_gated=True,   # this server's tools are unsearchable; only a skill pre-activation unlocks
)
```

### Local tools: pre-built ToolCard declaration

```python
def _unsearchable_card(name: str, description: str, input_params: dict) -> ToolCard:
    return ToolCard(
        id=name,
        name=name,
        description=description,
        input_params=input_params,
        properties={"progressive_discovery": {"searchable": False}},
    )

@tool(card=_unsearchable_card(name="get_weather", description="Get city weather", input_params={...}))
def get_weather(city: str) -> str: ...
```

### Assembly

`SkillUseRail` only needs its skill directory — no tool sources of its own:

```python
skill_rail = SkillUseRail(
    skills_dir=str(skills_dir),
    skill_mode="all",
)

agent = create_deep_agent(
    model=model,
    mcps=[mcp_server],              # skill_gated=True: include_tools names the bare underlying name
    tools=[get_weather, get_time],  # get_weather declared unsearchable; get_time not (see below)
    rails=[skill_rail],
    progressive_tool_enabled=True,   # prerequisite
)
```

- Activating `weather-search` pre-activates `get_weather` (authorization through the progressive layer's native channel)
- Tools **without the hiding declaration** (e.g. `get_time`) are unaffected: they stay `tool_search`-findable; listing one in `include_tools` still pre-activates it on activation (an extra unlock path that does not change its visibility)
- `skill_complete` revokes that skill's grants; the user's own `tool_search` discoveries of the same names are untouched

## Full Example

See the example at `examples/skill_use/skill_gated_tool_disclosure.py` (with its companion `examples/skill_use/skills/weather-search/SKILL.md`) and the unit tests at `tests/unit_tests/harness/rails/skills/test_skill_tool_disclosure.py` (covering agent-level tools, agent-level mcps, and both mixed).
