# coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Skill-gated tool disclosure (``metadata.include_tools``) unit tests.

Covers the SkillUseRail feature that keeps MCP tools and tool instances out
of the model context until the skill listing them is activated:

- ``_parse_include_tools`` front matter parsing
- disclosure on a successful ``skill_tool`` SKILL.md read (dict and raw JSON
  string tool arguments, the real ``ToolCall.arguments`` shape)
- the three ``skill_tools`` forms (name pool, tool instances, resolver) and
  the resolver name normalization for MCP underlying names
- per-call visibility filtering and ``skill_complete`` revocation
- the allowlist candidate-pool cap
- ``init``/``uninit`` ownership: instance registration and shared-MCP immunity
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from openjiuwen.core.foundation.tool.base import Tool, ToolCard
from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    ModelCallInputs,
    ToolCallInputs,
)
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.rails.skills.skill_use_rail import (
    SkillUseRail,
    _DISCLOSED_SKILL_TOOLS_KEY,
    _SKILL_RELAY_NESTED_KEY,
    _parse_include_tools,
    get_current_skill_name,
    set_current_skill_name,
)
from tests.unit_tests.harness.test_skill_rail import _SessionState


@pytest.fixture(autouse=True)
def _reset_mcp_lease_registry():
    """Isolate the module-level MCP lease registry between tests.

    ``_MCP_RAIL_CREATED`` / ``_MCP_SERVER_LEASES`` live in the
    ``mcp_lease`` collaborator module (re-exported by ``skill_use_rail`` for
    read access); the reset must target their home namespace.
    """
    import openjiuwen.harness.rails.skills.mcp_lease as _lease_mod
    import openjiuwen.harness.rails.skills.skill_use_rail as _rail_mod

    saved_created = set(_lease_mod._MCP_RAIL_CREATED)
    saved_leases = None
    if _lease_mod._MCP_SERVER_LEASES is not None:
        import weakref

        saved_leases = weakref.WeakKeyDictionary(_lease_mod._MCP_SERVER_LEASES)
    saved_locks = dict(_lease_mod._MCP_SERVER_LOCKS)
    _lease_mod._MCP_RAIL_CREATED.clear()
    _lease_mod._MCP_SERVER_LEASES = None
    _lease_mod._MCP_SERVER_LOCKS.clear()
    yield
    _lease_mod._MCP_RAIL_CREATED.clear()
    _lease_mod._MCP_RAIL_CREATED.update(saved_created)
    _lease_mod._MCP_SERVER_LEASES = saved_leases
    _lease_mod._MCP_SERVER_LOCKS.clear()
    _lease_mod._MCP_SERVER_LOCKS.update(saved_locks)
    _ = _rail_mod  # namespace reference kept for symmetry


def _fake_mcp_config() -> McpServerConfig:
    return McpServerConfig(
        server_id="srv",
        server_name="srv",
        server_path="http://test/mcp",
        client_type="streamable-http",
    )


def _skip_mcp_registration(rail: SkillUseRail) -> None:
    """Short-circuit the resource-layer registration for tests that seed rail
    state directly (``_mcp_underlying_names``) and exercise only the
    disclosure/filter logic — ``before_model_call`` otherwise runs the ensure
    against the real resource manager (network)."""
    rail._mcp_lease._registration_done = True


def _write_skill_with_include_tools(root: Path, name: str, include_tools: Optional[str]) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    frontmatter = ["---", f"description: {name} skill"]
    if include_tools is not None:
        frontmatter.append("metadata:")
        frontmatter.append(f"  include_tools: {include_tools}")
    frontmatter.extend(["---", "", f"# {name}", ""])
    (skill_dir / "SKILL.md").write_text("\n".join(frontmatter), encoding="utf-8")
    return skill_dir


class _LocalTool(Tool):
    """Minimal concrete Tool used for the instance form of ``skill_tools``."""

    def __init__(self, name: str):
        super().__init__(ToolCard(id=f"{name}_id", name=name, description=f"local {name}"))

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> str:
        return "ok"

    async def stream(self, inputs: Dict[str, Any], **kwargs):  # pragma: no cover - abstract stub
        if False:
            yield None


def _tool_call_ctx(
    tool_args: Any,
    session: _SessionState,
    *,
    success: bool = True,
    tool_name: str = "skill_tool",
) -> AgentCallbackContext:
    return AgentCallbackContext(
        agent=None,
        inputs=ToolCallInputs(
            tool_name=tool_name,
            tool_args=tool_args,
            tool_result=SimpleNamespace(success=success),
        ),
        session=session,
    )


def _tools_ctx(names: List[str], session: _SessionState) -> AgentCallbackContext:
    return AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(tools=[SimpleNamespace(name=n) for n in names]),
        session=session,
    )


class _RelayAbilityManager:
    """Ability-manager double for exercising the tool_call relay dispatch."""

    def __init__(self, cards: Optional[Dict[str, Any]] = None):
        self._cards = cards or {}
        self.executed: Optional[Any] = None

    def get(self, name: str):
        return self._cards.get(name)

    async def execute(self, ctx, tool_call, session, parallel_tool_calls=False):
        from openjiuwen.core.foundation.llm.schema.message import ToolMessage

        self.executed = tool_call
        return [
            (
                ToolOutput(success=True, data={"ok": True}),
                ToolMessage(content="relay-done", tool_call_id=tool_call.id),
            )
        ]


def _relay_call_ctx(
    session: Any,
    context: Any = None,
    cards: Optional[Dict[str, Any]] = None,
) -> AgentCallbackContext:
    """A callback context shaped like the tool_call relay receives."""
    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall

    am = _RelayAbilityManager(cards)
    return AgentCallbackContext(
        agent=SimpleNamespace(ability_manager=am),
        inputs=ToolCallInputs(
            tool_call=ToolCall(id="c1", type="function", name="tool_call", arguments="{}"),
            tool_name="tool_call",
            tool_args={"name": "x"},
        ),
        session=session,
        context=context,
    )


async def _relay(
    rail: SkillUseRail,
    tool_name: str,
    session: Any,
    context: Any = None,
    cards: Optional[Dict[str, Any]] = None,
) -> "ToolOutput":
    """Invoke the rail's relay with a fake dispatch environment."""
    ctx = _relay_call_ctx(session, context, cards)
    return await rail._relay_skill_tool(tool_name, {}, session, ctx)


def _disclosed(session: _SessionState) -> set:
    raw = session.get_state(_DISCLOSED_SKILL_TOOLS_KEY)
    if isinstance(raw, str):
        raw = json.loads(raw)
    return {name for names in (raw or {}).values() for name in names}


# ---------------------------------------------------------------------------
# _parse_include_tools
# ---------------------------------------------------------------------------


@pytest.mark.level1
@pytest.mark.parametrize(
    "frontmatter,expected",
    [
        ({"metadata": {"include_tools": "a b c"}}, ["a", "b", "c"]),
        ({"metadata": {"include_tools": "a,b; c"}}, ["a", "b", "c"]),
        ({"metadata": {"include_tools": ["a", "b c"]}}, ["a", "b", "c"]),
        ({"metadata": {}}, []),
        ({}, []),
        ({"metadata": {"include_tools": 123}}, []),
        (None, []),
    ],
)
def test_parse_include_tools(frontmatter, expected):
    assert _parse_include_tools(frontmatter) == expected


@pytest.mark.level1
@pytest.mark.asyncio
async def test_load_skill_parses_include_tools_only_when_governance_enabled(tmp_path: Path):
    """include_tools is read only when mcp_servers / skill_tools is configured."""
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a tool_b")

    gated = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    gated_skill = await gated._load_skill(skill_dir, 0.0)
    assert gated_skill.include_tools == ["tool_a", "tool_b"]

    plain = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    plain_skill = await plain._load_skill(skill_dir, 0.0)
    assert plain_skill.include_tools == []


# ---------------------------------------------------------------------------
# Disclosure on skill_tool activation
# ---------------------------------------------------------------------------


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_tool_success_discloses_tools(tmp_path: Path):
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a tool_b")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}

    session = _SessionState("s1")
    ctx = _tool_call_ctx({"skill_name": "alpha"}, session)
    await rail.after_tool_call(ctx)

    assert _disclosed(session) == {"mcp_srv_tool_a", "mcp_srv_tool_b"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_tool_json_string_arguments_disclose(tmp_path: Path):
    """ToolCall.arguments arrives as a raw JSON string; disclosure must parse it."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    session = _SessionState("s1")
    ctx = _tool_call_ctx('{"skill_name": "alpha"}', session)
    await rail.after_tool_call(ctx)
    assert _disclosed(session) == {"mcp_srv_tool_a"}


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_args,success",
    [
        ({"skill_name": "alpha", "relative_file_path": "helper.py"}, True),  # helper read
        ({"skill_name": "alpha"}, False),  # failed read
        ("not-json", True),  # unparseable arguments
        ({"skill_name": ""}, True),  # no skill name
    ],
    ids=["helper-file", "failed", "bad-json", "no-name"],
)
async def test_no_disclosure_on_non_activating_calls(tmp_path: Path, tool_args, success):
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    session = _SessionState("s1")
    ctx = _tool_call_ctx(tool_args, session, success=success)
    await rail.after_tool_call(ctx)
    assert _disclosed(session) == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_without_include_tools_discloses_nothing(tmp_path: Path):
    """include_tools is the opt-in switch: no field, no disclosure."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", None)
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == set()


# ---------------------------------------------------------------------------
# _resolve_disclosure_names: the three skill_tools forms
# ---------------------------------------------------------------------------


@pytest.mark.level1
@pytest.mark.asyncio
async def test_default_form_maps_underlying_names_to_model_facing(tmp_path: Path):
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b", "other"}
    names = await rail._resolve_disclosure_names(["tool_a", "tool_b", "missing"], None)
    assert names == ["mcp_srv_tool_a", "mcp_srv_tool_b"]


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_tools_names_are_ignored(tmp_path: Path):
    """``skill_tools`` no longer accepts tool names.

    String items are dropped with a warning; a name-only list behaves like an
    omitted ``skill_tools`` (the default form: every include_tools match
    against the owned servers is disclosed). A static candidate cap belongs
    inside a resolver.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        skill_tools=["tool_a"],
    )
    assert rail._skill_tool_instances == []
    assert rail._skill_tool_instance_names == set()
    assert rail._skill_tool_resolver is None

    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}
    names = await rail._resolve_disclosure_names(["tool_a", "tool_b"], None)
    assert names == ["mcp_srv_tool_a", "mcp_srv_tool_b"]


@pytest.mark.level1
def test_plain_function_in_skill_tools_list_is_skipped():
    """A plain (undecorated) function carries no card/name and is skipped
    with a warning — governance silently stays off. This is the pitfall the
    instance-form live run diagnosed: an undecorated function in the list
    looks like a local tool to the author but is not a Tool instance.
    ``@tool``-decorated LocalFunctions are the instance form."""
    def plain_get_weather(city: str) -> str:
        """Get weather for a given city."""
        return f"It's always sunny in {city}!"

    rail = SkillUseRail(
        skills_dir="./nowhere",
        skill_mode="all",
        skill_tools=[plain_get_weather],
    )
    assert rail._skill_tool_instances == []
    assert rail._skill_tool_instance_names == set()
    assert rail._skill_tool_resolver is None
    assert not rail._skill_tool_governance_enabled()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_bare_function_as_skill_tools_acts_as_resolver():
    """Passing a bare function (not wrapped in a list) is the resolver form:
    the function is called as ``resolver(tool_name, session)`` — a plain
    single-argument function fails per name (warned), nothing discloses.
    Documents the misuse behavior rather than leaving it silent."""
    def plain_get_weather(city: str) -> str:
        return f"It's always sunny in {city}!"

    rail = SkillUseRail(
        skills_dir="./nowhere",
        skill_mode="all",
        skill_tools=plain_get_weather,
    )
    # The bare callable became the resolver.
    assert rail._skill_tool_resolver is plain_get_weather
    assert rail._skill_tool_instances == []

    # Resolution fails per name (TypeError on the extra argument) and is
    # warned — fail-closed, no disclosure.
    names = await rail._resolve_disclosure_names(["get_weather"], None)
    assert names == []


@pytest.mark.level1
@pytest.mark.parametrize(
    "relative_file_path,expect_disclosed",
    [
        (None, True),           # absent: the tool defaults to the root file
        ("", True),             # empty normalizes to the root file
        ("SKILL.md", True),     # plain root
        ("skill", True),        # extension-less spelling normalizes to the root
        ("./SKILL.md", False),  # not normalized: the framework judges it non-root
        (".\\SKILL.md", False), # same
        ("sub/SKILL.md", False),  # nested sub-skill
        ("helper.py", False),   # helper file
    ],
    ids=["absent", "empty", "plain", "no-ext", "dot-slash", "backslash", "nested", "helper"],
)
@pytest.mark.asyncio
async def test_disclosure_normalizes_relative_file_path(
    tmp_path: Path, relative_file_path, expect_disclosed: bool
):
    """Root SKILL.md reads are judged with the framework's own normalization
    (``normalize_relative_file_path == ROOT_SKILL_FILE``), matching how
    ``is_root_skill_load`` judges them — including its quirks: extension-less
    ``skill`` is the root file, while ``./SKILL.md`` is not."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    args = {"skill_name": "alpha"}
    if relative_file_path is not None:
        args["relative_file_path"] = relative_file_path
    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx(args, session))
    if expect_disclosed:
        assert _disclosed(session) == {"mcp_srv_tool_a"}
    else:
        assert _disclosed(session) == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_listing_failure_leaves_registration_retryable(monkeypatch):
    """A failed tool-schema fetch must not permanently disable the server.

    The listing failure fails closed for the invoke (empty underlying names)
    but leaves ``_mcp_registration_done`` unset, so the next invoke retries
    the listing against the already-registered server and can heal.
    """
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()
    calls = {"list": 0}

    def fake_get_config(server_id):
        return mcp_config  # already registered: the add path is skipped

    async def fake_infos(server_id=None, **kwargs):
        calls["list"] += 1
        if calls["list"] == 1:
            raise RuntimeError("transient schema fetch failure")
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(get_mcp_server_config=fake_get_config, get_mcp_tool_infos=fake_infos),
    )

    rail = SkillUseRail(
        skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config]
    )
    ctx = SimpleNamespace(agent=None)

    # First ensure: listing fails — fail closed, but retry stays armed.
    await rail._ensure_skill_mcp_servers(ctx)
    assert rail._mcp_registration_done is False
    assert rail._mcp_underlying_names["srv"] == set()

    # Second ensure (next invoke): listing succeeds, names fill, done commits.
    await rail._ensure_skill_mcp_servers(ctx)
    assert rail._mcp_underlying_names["srv"] == {"tool_a"}
    assert rail._mcp_registration_done is True
    assert calls["list"] == 2


@pytest.mark.level1
@pytest.mark.asyncio
async def test_multi_server_partial_listing_failure_stays_retryable(monkeypatch):
    """One server's listing failure must not be masked by another's success.

    Regression for the multi-server ``listing_failed`` reset: with [srv_a,
    srv_b] where srv_a's first ``get_mcp_tool_infos`` raises and srv_b lists
    cleanly, the aggregate ``listing_failed`` flag used to be reset to False
    by srv_b's first success (``previous is None``), committing
    ``_registration_done = True`` and permanently locking srv_a out of
    retries. The fix makes ``listing_failed`` monotonic (False -> True only
    within one call) and tracks widen/shrink via a separate ``changed``
    flag, so srv_a stays armed for the next invoke and heals.
    """
    from openjiuwen.core.runner import Runner

    srv_a = McpServerConfig(
        server_id="srv_a", server_name="srv_a", server_path="http://test/a",
        client_type="streamable-http",
    )
    srv_b = McpServerConfig(
        server_id="srv_b", server_name="srv_b", server_path="http://test/b",
        client_type="streamable-http",
    )
    configs = {"srv_a": srv_a, "srv_b": srv_b}
    # Per-server call counters; srv_a fails on its first listing only.
    calls = {"srv_a": 0, "srv_b": 0}

    def fake_get_config(server_id):
        return configs[server_id]  # both already registered: add path skipped

    async def fake_infos(server_id=None, **kwargs):
        calls[server_id] += 1
        if server_id == "srv_a" and calls["srv_a"] == 1:
            raise RuntimeError("srv_a transient schema fetch failure")
        return [SimpleNamespace(name=f"tool_{server_id}", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(get_mcp_server_config=fake_get_config, get_mcp_tool_infos=fake_infos),
    )

    rail = SkillUseRail(
        skills_dir="./nowhere", skill_mode="all", mcp_servers=[srv_a, srv_b]
    )
    ctx = SimpleNamespace(agent=None)

    # First ensure: srv_a fails, srv_b succeeds. The old bug committed
    # registration_done here (srv_b reset the aggregate listing_failed);
    # it must stay False so srv_a retries.
    widened = await rail._ensure_skill_mcp_servers(ctx)
    assert rail._mcp_registration_done is False
    assert rail._mcp_underlying_names["srv_a"] == set()
    assert rail._mcp_underlying_names["srv_b"] == {"tool_srv_b"}
    # srv_b went from unknown to listed -> the caller must react (materialize).
    assert widened is True

    # Second ensure (next invoke): srv_a recovers, both list, done commits.
    widened = await rail._ensure_skill_mcp_servers(ctx)
    assert rail._mcp_underlying_names["srv_a"] == {"tool_srv_a"}
    assert rail._mcp_underlying_names["srv_b"] == {"tool_srv_b"}
    assert rail._mcp_registration_done is True
    # srv_a went from empty to listed -> widen signal.
    assert widened is True

    # Third ensure: steady state — nothing moved, no spurious widen signal.
    widened = await rail._ensure_skill_mcp_servers(ctx)
    assert widened is False
    assert calls["srv_a"] == 2
    assert calls["srv_b"] == 2


@pytest.mark.level1
@pytest.mark.asyncio
async def test_existing_resource_registration_with_changed_config_fails_loud(monkeypatch):
    """A rebuilt agent reusing a server_id with a changed config must raise,
    not silently operate the stale registration (mirrors the
    ``_register_pending_mcps`` identity rule; ``allowed_tools`` is an
    agent-level policy and excluded from the comparison)."""
    from openjiuwen.core.runner import Runner

    registered = {"config": _fake_mcp_config()}

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: registered["config"],
            get_mcp_tool_infos=fake_infos,
        ),
    )

    # Identical connection identity: the existing registration is reused.
    same_config = _fake_mcp_config()  # same server_id/path/name as registered
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[same_config])
    await rail._ensure_skill_mcp_servers(SimpleNamespace(agent=None))
    assert rail._mcp_registration_done is True
    assert rail._mcp_underlying_names["srv"] == {"tool_a"}

    # Changed config under the same server_id: fail loud.
    changed_config = McpServerConfig(
        server_id="srv", server_name="srv",
        server_path="http://changed-host/mcp", client_type="streamable-http",
    )
    rail2 = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[changed_config])
    with pytest.raises(RuntimeError, match="already registered with a different config"):
        await rail2._ensure_skill_mcp_servers(SimpleNamespace(agent=None))


@pytest.mark.level1
def test_init_checks_add_result_before_claiming_ownership():
    """A duplicate add discovered between the get() precheck and add() must
    not be recorded as this rail's own server — uninit would otherwise tear
    down the other owner's ability registration."""
    mcp_config = _fake_mcp_config()
    am = _RecordingAbilityManager()
    am.add_result = SimpleNamespace(added=False, reason="duplicate_mcp_server")
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    rail.init(_fake_agent(am))
    assert rail._mcp_servers == []
    assert rail._mcp_ability_added == set()


@pytest.mark.level1
def test_repeated_init_keeps_owned_mcp_governance():
    """init re-run without an intervening uninit must not mistake the rail's
    own registration for a foreign one and permanently drop the server from
    ``_mcp_servers`` (which would kill gating, allowlist sync and release
    ownership)."""
    mcp_config = _fake_mcp_config()
    am = AbilityManager(owner_id="test-agent")
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    agent = _fake_agent(am)

    rail.init(agent)
    assert rail._mcp_servers == [mcp_config]
    assert rail._mcp_ability_added == {"srv"}
    assert am.get("srv") is not None

    # Repeated init: the get() hit is this rail's OWN registration —
    # governance is retained, not discarded.
    rail.init(agent)
    assert rail._mcp_servers == [mcp_config]
    assert rail._mcp_ability_added == {"srv"}

    # The ownership bookkeeping still lets a later uninit tear it down.
    rail.uninit(agent)
    assert am.get("srv") is None


@pytest.mark.level1
@pytest.mark.asyncio
async def test_before_model_call_registers_mcp_without_before_invoke(monkeypatch):
    """Task-loop paths that skip before_invoke still register the owned MCP
    servers when they reach the model boundary."""
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()
    added = {"servers": []}

    async def fake_add(server_config, tag=None, **kwargs):
        added["servers"].append(server_config.server_id)
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: None,
            add_mcp_server=fake_add,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    session = _SessionState("s1")
    ctx = _tools_ctx(["skill_tool", "mcp_srv_tool_a"], session)
    await rail.before_model_call(ctx)
    assert added["servers"] == ["srv"]
    assert rail._mcp_registration_done is True
    assert rail._mcp_underlying_names["srv"] == {"tool_a"}
    assert rail._mcp_resource_added == {"srv"}
    # The filter still hid the undisclosed tool on this first call.
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]


@pytest.mark.level1
@pytest.mark.asyncio
async def test_before_model_call_resyncs_allowlist_after_first_scan(monkeypatch, tmp_path: Path):
    """On the task-loop path the first skill scan happens *inside*
    before_model_call, after ensure already synced an empty-skill allowlist.
    The scan's include_tools union must reach the allowlist, and the widened
    allowlist must materialize the MCP cards (registry bump) so the ReAct
    loop re-lists the tools."""
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.prompts.builder import SystemPromptBuilder

    mcp_config = _fake_mcp_config()

    async def fake_add(server_config, tag=None, **kwargs):
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: None,
            add_mcp_server=fake_add,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    am = _RecordingAbilityManager()
    list_calls = {"count": 0}

    async def fake_list_tool_info(names=None, mcp_server_name=None):
        list_calls["count"] += 1
        return []

    am.list_tool_info = fake_list_tool_info

    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all", mcp_servers=[mcp_config])
    rail.system_prompt_builder = SystemPromptBuilder()
    rail.attachment_manager = None
    rail._governance_ability_manager = am
    rail._owned_skill_tool_cards = {}
    _skip_mcp_registration(rail)  # resource state is driven by the fakes

    session = _SessionState("s1")
    ctx = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(tools=[SimpleNamespace(name="skill_tool")]),
        session=session,
    )
    await rail.before_model_call(ctx)

    # The in-call scan populated the skill view and widened the allowlist.
    assert [skill.name for skill in rail.skills] == ["alpha"]
    assert am.allowlists["srv"] == {"tool_a"}
    # The widening triggered exactly one MCP card materialization.
    assert list_calls["count"] == 1
    # The next call finds the allowlist unchanged: no re-materialization.
    ctx2 = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(tools=[SimpleNamespace(name="skill_tool")]),
        session=session,
    )
    await rail.before_model_call(ctx2)
    assert list_calls["count"] == 1


@pytest.mark.level1
@pytest.mark.asyncio
async def test_materialize_pins_governed_mcp_cards_direct(tmp_path):
    """Governed MCP cards are pinned DIRECT + declared after materialization.

    F3 (门控绕过 / 反向拦截): ProgressiveToolRail's deferred catalog and
    ``before_tool_call`` only act on ``DEFERRED`` cards. The exposure policy
    may have marked a freshly materialized governed card ``DEFERRED`` (it is
    not in any direct allowlist); pinning it ``DIRECT`` + declared afterwards
    keeps it out of the BM25 index (``tool_search`` cannot find it) and lets
    progressive's ``before_tool_call`` pass the nested relay execution
    through. The per-call filter and the direct-call interception still
    enforce skill-gated visibility.
    """
    from openjiuwen.core.foundation.tool import ToolExposure
    from openjiuwen.core.foundation.tool.mcp.base import McpToolCard

    mcp_config = _fake_mcp_config()
    rail = SkillUseRail(
        skills_dir=str(tmp_path), skill_mode="all", mcp_servers=[mcp_config]
    )
    am = _RecordingAbilityManager()
    # Simulate the progressive exposure policy having deferred the card that
    # list_tool_info materializes.
    deferred_card = McpToolCard(
        server_name="srv",
        server_id="srv",
        id="srv_tool_a",
        name="mcp_srv_tool_a",
        description="d",
        input_params={},
    )
    deferred_card.exposure = ToolExposure.DEFERRED

    async def fake_list_tool_info(*args, **kwargs):
        am.registered["mcp_srv_tool_a"] = deferred_card
        return []

    am.list_tool_info = fake_list_tool_info
    rail._governance_ability_manager = am
    # underlying_names is what ensure() populates; set it directly so the
    # governed-name computation sees the owned server's listed tool.
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    await rail._materialize_governance_mcp_cards()

    assert deferred_card.exposure == ToolExposure.DIRECT
    assert deferred_card.get_exposure_declared() is True


@pytest.mark.level1
def test_is_relay_dispatched_rejects_progressive_nested_flag():
    """F3 (门控绕过): the direct-call interception no longer lets
    ProgressiveToolRail's nested flag bypass skill governance.

    After governed cards are pinned DIRECT (excluded from progressive's
    deferred catalog) progressive's relay can never legitimately dispatch a
    governed name, so accepting its nested flag would only open a bypass
    through progressive's ``tool_call``. Only the skill rail's own nested
    flag passes; a progressive-relayed governed call is intercepted instead
    (fail-closed).
    """
    from openjiuwen.harness.rails.skills.skill_disclosure import (
        _SKILL_RELAY_NESTED_KEY,
        is_relay_dispatched,
    )

    assert is_relay_dispatched({_SKILL_RELAY_NESTED_KEY: True}) is True
    assert is_relay_dispatched({}) is False
    assert is_relay_dispatched("nope") is False
    try:
        from openjiuwen.harness.rails.progressive_tool_rail import (
            _NESTED_TOOL_CALL_KEY as PROG_KEY,
        )
    except Exception:
        PROG_KEY = None
    if PROG_KEY is not None:
        assert is_relay_dispatched({PROG_KEY: True}) is False


@pytest.mark.level1
@pytest.mark.asyncio
async def test_rebind_tool_call_relay_recovers_from_progressive_overwrite(monkeypatch):
    """F3 plan A (claim 1): ``_rebind_tool_call_relay`` takes ``tool_call``
    back from a later rail's refresh-overwrite, on a REAL AbilityManager.

    ``add_ability`` rewrites every stateful tool's ``card.id`` to
    ``f"{card.name}_{owner_id}"`` and, on a same-id re-add, refresh-overwrites
    the binding to the newest instance (the ``refreshed_tool`` branch) — it
    does NOT dedup-skip. So a second rail (ProgressiveToolRail) initing after
    SkillUseRail displaces SkillUseRail's ToolCallTool. ``before_invoke``'s
    re-bind is the last registrant, so it wins the binding back. This
    exercises the real ``AbilityManager`` path, not a mock.

    Also covers A.3 in passing: the relay's dispatch sets both nested flags.
    """
    from openjiuwen.core.foundation.tool import ToolExposure
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.tools.tool_discovery.tool_call import ToolCallTool

    # add_ability's stateful path calls Runner.resource_mgr.add_tool(refresh=True).
    monkeypatch.setattr(
        Runner, "resource_mgr", SimpleNamespace(add_tool=lambda *a, **k: None)
    )
    am = AbilityManager(owner_id="agent_x")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all")
    # Simulate init's relay registration without driving the full skill scan:
    # build our relay, register it on the real AbilityManager, and record what
    # init would record on the rail.
    our_relay = ToolCallTool(
        call_tool=rail._relay_skill_tool, language="cn", agent_id="agent_x"
    )
    our_relay.card.exposure = ToolExposure.DIRECT
    our_relay.card.set_exposure_declared(True)
    am.add_ability(our_relay.card, our_relay)
    rail._owned_skill_tool_cards["tool_call"] = our_relay.card
    rail._tool_call_relay = our_relay
    rail._governance_ability_manager = am
    assert am.get("tool_call") is our_relay.card  # ours right after our init

    # A later-initialized rail refresh-overwrites tool_call (claim 1).
    prog_relay = ToolCallTool(
        call_tool=lambda *a, **k: None, language="cn", agent_id="agent_x"
    )
    am.add_ability(prog_relay.card, prog_relay)
    assert am.get("tool_call") is not our_relay.card  # progressive won at init

    # before_invoke re-bind recovers ours (last registrant wins via refresh).
    rail._rebind_tool_call_relay()
    assert am.get("tool_call") is our_relay.card  # A.2: our relay won back

    # Idempotent: a second re-bind is a no-op (already ours → no registry bump).
    rev_before = am.registry_revision
    rail._rebind_tool_call_relay()
    assert am.registry_revision == rev_before


@pytest.mark.level1
@pytest.mark.asyncio
async def test_before_model_call_rebinds_relay_on_task_loop_path(monkeypatch):
    """F3 plan A task-loop hole: ``before_model_call`` re-binds ``tool_call``
    when BEFORE_INVOKE was skipped (task-loop paths reach the model boundary
    without it). Without this re-bind the task-loop iteration would serve
    tool_call from ProgressiveToolRail's ``_call_discovered_tool``, rejecting
    skill-disclosed names and DIRECT governed cards.
    """
    from openjiuwen.core.foundation.tool import ToolExposure
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.tools.tool_discovery.tool_call import ToolCallTool

    monkeypatch.setattr(
        Runner, "resource_mgr", SimpleNamespace(add_tool=lambda *a, **k: None)
    )
    am = AbilityManager(owner_id="agent_x")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[_fake_mcp_config()])
    rail.system_prompt_builder = None  # take the no-prompt-sync early return
    rail._governance_ability_manager = am

    # Our relay registered, then a later rail refresh-overwrote it (claim 1).
    our_relay = ToolCallTool(
        call_tool=rail._relay_skill_tool, language="cn", agent_id="agent_x"
    )
    our_relay.card.exposure = ToolExposure.DIRECT
    our_relay.card.set_exposure_declared(True)
    am.add_ability(our_relay.card, our_relay)
    rail._owned_skill_tool_cards["tool_call"] = our_relay.card
    rail._tool_call_relay = our_relay
    prog_relay = ToolCallTool(call_tool=lambda *a, **k: None, language="cn", agent_id="agent_x")
    am.add_ability(prog_relay.card, prog_relay)
    assert am.get("tool_call") is not our_relay.card  # progressive owns it

    # Skip before_invoke (task-loop); drive before_model_call directly. Stub
    # the ensure/filter/sync internals so the re-bind is the exercised path.
    async def _noop_ensure(ctx):
        return False
    rail._ensure_skill_mcp_servers = _noop_ensure
    rail._sync_governance_allowlist = lambda: False
    rail._filter_undisclosed_skill_tools = lambda ctx: None

    ctx = AgentCallbackContext(
        agent=SimpleNamespace(ability_manager=am, card=SimpleNamespace(id="agent_x")),
        inputs=ModelCallInputs(tools=[]),
        session=_SessionState("s1"),
    )
    await rail.before_model_call(ctx)

    # The task-loop path recovered the binding for our relay.
    assert am.get("tool_call") is our_relay.card


@pytest.mark.level1
@pytest.mark.asyncio
async def test_reused_resource_registration_is_never_released(monkeypatch):
    """A pre-existing resource-layer registration is shared: the rail never
    records it as self-created, and uninit's scheduled release must not
    remove it."""
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()
    removed = {"ids": []}

    async def fake_remove(server_id=None, **kwargs):
        removed["ids"].append(server_id)
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: mcp_config,  # pre-registered
            remove_mcp_server=fake_remove,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    await rail._ensure_skill_mcp_servers(SimpleNamespace(agent=None))
    # Reused registration: never recorded as self-created.
    assert rail._mcp_registration_done is True
    assert rail._mcp_resource_added == set()

    # Teardown does not touch the shared registration.
    rail.uninit(_fake_agent(None))
    for _ in range(3):
        await asyncio.sleep(0)
    await rail.release_skill_mcp_servers()
    assert removed["ids"] == []


@pytest.mark.level1
@pytest.mark.asyncio
async def test_release_skill_mcp_servers_releases_only_self_created(monkeypatch):
    """release_skill_mcp_servers removes exactly the self-created resource
    registrations, snapshotting the set so a re-registered rail's fresh
    servers survive an earlier scheduled release."""
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()
    removed = {"ids": []}

    async def fake_add(server_config, tag=None, **kwargs):
        return SimpleNamespace(is_err=lambda: False)

    async def fake_remove(server_id=None, **kwargs):
        removed["ids"].append(server_id)
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: None,
            add_mcp_server=fake_add,
            remove_mcp_server=fake_remove,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    await rail._ensure_skill_mcp_servers(SimpleNamespace(agent=None))
    assert rail._mcp_resource_added == {"srv"}

    # Uninit schedules the background release; yield to let it run.
    rail.uninit(_fake_agent(None))
    for _ in range(3):
        await asyncio.sleep(0)
    assert removed["ids"] == ["srv"]
    assert rail._mcp_resource_added == set()
    await rail.release_skill_mcp_servers()  # second call: nothing left
    assert removed["ids"] == ["srv"]

    # A re-registered rail accumulates fresh ids and is not swept.
    await rail._ensure_skill_mcp_servers(SimpleNamespace(agent=None))
    assert rail._mcp_resource_added == {"srv"}
    assert removed["ids"] == ["srv"]


@pytest.mark.level1
@pytest.mark.asyncio
async def test_reinit_before_scheduled_release_cancels_task_and_reclaims(monkeypatch):
    """uninit's scheduled release is snapshotted at schedule time and cancelled
    when the rail re-initializes before the task runs: a late task must never
    tear down freshly re-registered resources."""
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()
    removed = {"ids": []}

    async def fake_add(server_config, tag=None, **kwargs):
        return SimpleNamespace(is_err=lambda: False)

    async def fake_remove(server_id=None, **kwargs):
        removed["ids"].append(server_id)
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: None,
            add_mcp_server=fake_add,
            remove_mcp_server=fake_remove,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    await rail._ensure_skill_mcp_servers(SimpleNamespace(agent=None))
    assert rail._mcp_resource_added == {"srv"}

    # Uninit schedules the release but the task has not run yet...
    rail.uninit(_fake_agent(None))
    assert rail._mcp_lease._release_task is not None

    # ...the rail is re-initialized first: the pending task is cancelled and
    # the ids re-claimed as this rail's own.
    rail.init(_fake_agent(_RecordingAbilityManager()))
    assert rail._mcp_resource_added == {"srv"}

    # Yield: the cancelled task must not have removed anything.
    for _ in range(3):
        await asyncio.sleep(0)
    assert removed["ids"] == []
    assert rail._mcp_resource_added == {"srv"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_stale_disclosure_is_pruned_when_skill_view_shrinks(tmp_path: Path):
    """A disclosure records what an activation revealed at that moment; when
    the granting skill's include_tools shrinks (or the skill goes away), the
    stale names stop counting. The instance variant is the one no allowlist
    backstops, so it must be pruned at read time."""
    local = _LocalTool("my_local_tool")
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        skill_tools=[local],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a my_local_tool")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a", "my_local_tool"}

    # Governed names stay out of the array; the relay dispatches what the
    # current view still admits.
    ctx = _tools_ctx(["skill_tool", "mcp_srv_tool_a", "my_local_tool"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    cards = {
        "mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a"),
        "my_local_tool": ToolCard(id="y", name="my_local_tool"),
    }
    assert (await _relay(rail, "mcp_srv_tool_a", session, cards=cards)).success is True
    assert (await _relay(rail, "my_local_tool", session, cards=cards)).success is True

    # The skill view shrinks: only tool_a remains declared. tool_a keeps its
    # disclosure; the stale instance name is pruned and rejected by the relay
    # even though nothing but the skill view changed.
    rail.skills = [SimpleNamespace(include_tools=["tool_a"])]
    ctx = _tools_ctx(["skill_tool", "mcp_srv_tool_a", "my_local_tool"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    assert (await _relay(rail, "mcp_srv_tool_a", session, cards=cards)).success is True
    stale = await _relay(rail, "my_local_tool", session, cards=cards)
    assert stale.success is False

    # The skill disappears entirely: both disclosures stop counting.
    rail.skills = []
    ctx = _tools_ctx(["skill_tool", "mcp_srv_tool_a", "my_local_tool"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    assert (await _relay(rail, "mcp_srv_tool_a", session, cards=cards)).success is False

    # The session map itself is untouched (read-time pruning only).
    assert _disclosed(session) == {"mcp_srv_tool_a", "my_local_tool"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_resolver_disclosed_names_are_not_pruned_by_union(tmp_path: Path):
    """A resolver owns the name mapping: its disclosed names cannot be
    re-derived from the include_tools union, so read-time pruning must not
    judge them stale."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        # The resolver maps include-name tool_a onto a *different* tool.
        skill_tools=lambda tool_name, session: (
            ["mcp_srv_tool_b"] if tool_name == "tool_a" else []
        ),
    )
    rail.skills = [SimpleNamespace(name="alpha", include_tools=["tool_a"])]
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}
    _skip_mcp_registration(rail)

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_b"}

    # The resolver-disclosed name is relay-authorized even though it is not
    # derivable from the union (tool_b is not in any include_tools list).
    ctx = _tools_ctx(["skill_tool", "mcp_srv_tool_b", "mcp_srv_tool_a"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    result = await _relay(rail, "mcp_srv_tool_b", session, cards={"mcp_srv_tool_b": ToolCard(id="x", name="mcp_srv_tool_b")})
    assert result.success is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_before_invoke_widening_is_materialized_by_the_following_listing(
    monkeypatch, tmp_path: Path
):
    """The BEFORE_INVOKE allowlist widening needs no explicit materialization:
    the invoke-preparation tool listing that follows it materializes the
    cards. This pins the invariant the before_invoke comment describes."""
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()

    async def fake_add(server_config, tag=None, **kwargs):
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: None,
            add_mcp_server=fake_add,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    am = AbilityManager(owner_id="test-agent")
    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all", mcp_servers=[mcp_config])
    rail.init(_fake_agent(am))

    session = _SessionState("s1")
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=session)
    await rail.before_invoke(ctx)
    assert [skill.name for skill in rail.skills] == ["alpha"]
    assert rail._last_applied_allowlists.get("srv") == frozenset({"tool_a"})

    # What the invoke preparation does right after BEFORE_INVOKE: the
    # listing materializes the widened allowlist into registered cards.
    names = [t.name for t in await am.list_tool_info()]
    assert "mcp_srv_tool_a" in names


@pytest.mark.level1
@pytest.mark.asyncio
async def test_instance_form_full_chain_with_real_ability_manager(tmp_path: Path):
    """Instance form end-to-end on a real AbilityManager, mirroring the
    live-verified flow: registered and executable, hidden before the
    activation, disclosed by the include_tools match, revealed after."""
    local = _LocalTool("my_local_tool")
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "my_local_tool")

    am = AbilityManager(owner_id="test-agent")
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        skill_tools=[local],
    )
    rail.init(_fake_agent(am))

    # Registered and executable; listed for the model context.
    assert am.get("my_local_tool") is not None
    listed = [t.name for t in await am.list_tool_info()]
    assert "my_local_tool" in listed

    session = _SessionState("s1")

    # Kept out of the array; the relay rejects before activation.
    ctx = _tools_ctx(["skill_tool", "my_local_tool"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    denied = await _relay(rail, "my_local_tool", session, cards={"my_local_tool": local.card})
    assert denied.success is False

    # Activation discloses by the include_tools match on card.name, and the
    # schema appendix rides the skill_tool result.
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    inputs = ToolCallInputs(
        tool_name="skill_tool",
        tool_args={"skill_name": "alpha"},
        tool_result=SimpleNamespace(success=True, data={"content": "SKILL body"}),
        tool_msg=SimpleNamespace(content="SKILL body"),
    )
    await rail.after_tool_call(AgentCallbackContext(agent=None, inputs=inputs, session=session))
    assert _disclosed(session) == {"my_local_tool"}
    assert "my_local_tool" in str(inputs.tool_msg.content)
    assert "tool_call" in str(inputs.tool_msg.content)

    # The relay dispatches on the next call; the array stays constant.
    ctx2 = _tools_ctx(["skill_tool", "my_local_tool"], session)
    await rail.before_model_call(ctx2)
    assert [t.name for t in ctx2.inputs.tools] == ["skill_tool"]
    ok = await _relay(rail, "my_local_tool", session, cards={"my_local_tool": local.card})
    assert ok.success is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_resolver_receives_the_session(tmp_path: Path):
    """The resolver is invoked once per include name with the session passed
    through — the documented duck-typed contract."""
    seen: Dict[str, Any] = {}

    async def resolver(tool_name: str, session) -> list:
        seen[tool_name] = session
        return []

    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        skill_tools=resolver,
    )
    rail.skills = [SimpleNamespace(name="alpha", include_tools=["tool_a", "tool_b"])]

    session = _SessionState("s1")
    await rail._resolve_disclosure_names(["tool_a", "tool_b"], session)
    assert seen == {"tool_a": session, "tool_b": session}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_sessionless_disclosure_does_not_leak_across_invokes(tmp_path: Path):
    """The sessionless fallback is invoke-scoped.

    A disclosure made during one sessionless invoke (no session, or a session
    without get_state) must not carry into the next invoke on the same rail:
    the second invoke hides the tools again until the skill is re-activated.
    Within one invoke the disclosure still survives between model calls.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    # Invoke 1 (sessionless): activation discloses into the fallback...
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, None))
    assert rail._get_disclosed_tool_names(None) == {"mcp_srv_tool_a"}

    # ...and the disclosure survives between the invoke's model calls (the
    # array stays constant; the relay accepts within the invoke).
    ctx = _tools_ctx(["skill_tool", "mcp_srv_tool_a"], None)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    assert (await _relay(rail, "mcp_srv_tool_a", None, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")})).success is True

    # The invoke ends: attribution and the fallback are both dropped.
    await rail.after_invoke(SimpleNamespace(session=None))
    assert rail._get_disclosed_tool_names(None) == set()

    # Invoke 2 (sessionless): the relay rejects again until re-activation —
    # the previous invoke's authorization must not leak.
    ctx2 = _tools_ctx(["skill_tool", "mcp_srv_tool_a"], None)
    await rail.before_model_call(ctx2)
    assert [t.name for t in ctx2.inputs.tools] == ["skill_tool"]
    assert (await _relay(rail, "mcp_srv_tool_a", None, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")})).success is False

    # Re-activation in invoke 2 discloses afresh.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, None))
    ctx3 = _tools_ctx(["skill_tool", "mcp_srv_tool_a"], None)
    await rail.before_model_call(ctx3)
    assert [t.name for t in ctx3.inputs.tools] == ["skill_tool"]
    assert (await _relay(rail, "mcp_srv_tool_a", None, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")})).success is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_after_invoke_boundary_clears_only_the_sessionless_fallback(tmp_path: Path):
    """The after_invoke boundary contract in one place.

    The boundary drops the skill attribution and the sessionless fallback
    (cross-invocation leak guard), while a session-backed disclosure
    SURVIVES it — the boundary is not a revoke; revocation is
    skill_complete's job. Without the survival half, every cross-invoke
    revoke test could pass vacuously on an over-clearing boundary.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    session = _SessionState("s1")
    # One sessionless disclosure (into the fallback) and one session-backed
    # disclosure (into session state).
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, None))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert rail._disclosed_without_session != {}
    set_current_skill_name("alpha", session=session)

    await rail.after_invoke(SimpleNamespace(session=session))

    # Attribution dropped, sessionless fallback dropped...
    assert get_current_skill_name(session) is None
    assert rail._disclosed_without_session == {}
    # ...session-backed disclosure intact.
    assert _disclosed(session) == {"mcp_srv_tool_a"}
    # And the relay still dispatches after the boundary.
    assert (await _relay(rail, "mcp_srv_tool_a", session, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")})).success is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_manager_path_fills_include_tools(monkeypatch, tmp_path: Path):
    """SkillManager (the other Skill production path) fills include_tools
    with the same shared parser SkillUseRail uses, so both paths agree on
    what a Skill carries."""
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.single_agent.skills import skill_manager as sm_mod

    skill_dir = tmp_path / "alpha"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\ndescription: alpha skill\nmetadata:\n  include_tools: tool_a tool_b\n---\nbody",
        encoding="utf-8",
    )

    class _FakeFs:
        async def read_file(self, path, **kwargs):
            return SimpleNamespace(
                code=0, message="ok", data=SimpleNamespace(content=skill_md.read_text(encoding="utf-8"))
            )

    class _FakeOp:
        def fs(self):
            return _FakeFs()

    monkeypatch.setattr(
        Runner, "resource_mgr", SimpleNamespace(get_sys_operation=lambda oid: _FakeOp())
    )

    manager = sm_mod.SkillManager(sys_operation_id="test-op")
    skill = await manager._create_skill_from_path(skill_md, "sess-1")
    assert skill.name == "alpha"
    assert skill.description == "alpha skill"
    assert skill.include_tools == ["tool_a", "tool_b"]
    # The two production paths share the parser: identical front matter
    # yields identical include_tools on both.
    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all", mcp_servers=[_fake_mcp_config()])
    rail_skill = await rail._load_skill(skill_dir, 0.0)
    assert rail_skill.include_tools == skill.include_tools


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_manager_null_description_skips_skill(monkeypatch, tmp_path: Path):
    """A present-but-empty ``description:`` skips the skill (legacy
    semantics), instead of feeding None into the str-typed field; a missing
    description key keeps raising KeyError."""
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.single_agent.skills import skill_manager as sm_mod

    skill_dir = tmp_path / "alpha"
    skill_dir.mkdir()
    null_md = skill_dir / "SKILL.md"
    null_md.write_text("---\ndescription:\nmetadata:\n  include_tools: tool_a\n---\nbody", encoding="utf-8")

    class _FakeFs:
        def __init__(self, text):
            self._text = text

        async def read_file(self, path, **kwargs):
            return SimpleNamespace(code=0, message="ok", data=SimpleNamespace(content=self._text))

    class _FakeOp:
        def __init__(self, text):
            self._fs = _FakeFs(text)

        def fs(self):
            return self._fs

    monkeypatch.setattr(
        Runner, "resource_mgr", SimpleNamespace(get_sys_operation=lambda oid: _FakeOp(null_md.read_text(encoding="utf-8")))
    )
    manager = sm_mod.SkillManager(sys_operation_id="test-op")
    # description: null → skill skipped, no ValidationError.
    assert await manager._create_skill_from_path(null_md, "sess-1") is None

    # Missing description key → KeyError (legacy _load_description contract).
    missing_md = skill_dir / "SKILL2.md"
    missing_md.write_text("---\nname: x\n---\nbody", encoding="utf-8")
    monkeypatch.setattr(
        Runner, "resource_mgr", SimpleNamespace(get_sys_operation=lambda oid: _FakeOp(missing_md.read_text(encoding="utf-8")))
    )
    with pytest.raises(KeyError):
        await manager._create_skill_from_path(missing_md, "sess-1")


@pytest.mark.level1
def test_id_keyed_slot_rebinds_on_identity_mismatch():
    """A stale entry under a reused id can never leak into a live invoke:
    the slot store keeps a strong reference and verifies identity."""
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all")

    class _Ctx:
        pass

    live = _Ctx()
    other = _Ctx()
    # Simulate a stale entry that happens to sit at live's id.
    rail._disclosed_by_context[id(live)] = (other, {"alpha": ["mcp_srv_tool_a"]})
    slot = rail._sessionless_disclosed_slot(live)
    assert slot == {}  # rebound to the live context, stale content dropped
    assert rail._disclosed_by_context[id(live)][0] is live
    # The strong reference pins the context: a second access returns the
    # same slot object.
    assert rail._sessionless_disclosed_slot(live) is slot


@pytest.mark.level1
@pytest.mark.asyncio
async def test_concurrent_sessionless_invokes_are_isolated_by_context(tmp_path: Path):
    """Concurrent sessionless invokes each get their own disclosure slot.

    The slot is keyed by the invoke's ModelContext — the one object shared
    by that invoke's model calls and tool calls — so invoke A's disclosure
    is invisible to a concurrently running invoke B until B activates the
    skill itself, and B's boundary cleanup does not erase A's state.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    class _ModelContext:
        pass

    context_a = _ModelContext()  # invoke A
    context_b = _ModelContext()  # invoke B (concurrent, never activates)

    # Invoke A activates and discloses.
    await rail.after_tool_call(
        AgentCallbackContext(agent=None, inputs=ToolCallInputs(
            tool_name="skill_tool",
            tool_args={"skill_name": "alpha"},
            tool_result=SimpleNamespace(success=True),
        ), session=None, context=context_a)
    )

    # Invoke B's model call: the relay rejects (no leak from A).
    ctx_b = AgentCallbackContext(
        agent=None, inputs=ModelCallInputs(
            tools=[SimpleNamespace(name="skill_tool"), SimpleNamespace(name="mcp_srv_tool_a")]
        ), session=None, context=context_b,
    )
    await rail.before_model_call(ctx_b)
    assert [t.name for t in ctx_b.inputs.tools] == ["skill_tool"]
    cards = {"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")}
    assert (await _relay(rail, "mcp_srv_tool_a", None, context=context_b, cards=cards)).success is False

    # Invoke A's model call: its own disclosure dispatches.
    ctx_a = AgentCallbackContext(
        agent=None, inputs=ModelCallInputs(
            tools=[SimpleNamespace(name="skill_tool"), SimpleNamespace(name="mcp_srv_tool_a")]
        ), session=None, context=context_a,
    )
    await rail.before_model_call(ctx_a)
    assert [t.name for t in ctx_a.inputs.tools] == ["skill_tool"]
    assert (await _relay(rail, "mcp_srv_tool_a", None, context=context_a, cards=cards)).success is True

    # Invoke B ends (empty, no activation): its boundary cleanup must not
    # erase invoke A's still-live disclosure.
    await rail.after_invoke(
        AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=None, context=context_b)
    )
    assert (await _relay(rail, "mcp_srv_tool_a", None, context=context_a, cards=cards)).success is True

    # Invoke A ends: its own slot is dropped.
    await rail.after_invoke(
        AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=None, context=context_a)
    )
    assert rail._disclosed_by_context == {}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_direct_call_to_governed_tool_is_rejected(tmp_path: Path):
    """A hallucinated direct call to a governed name is rejected with a
    pointer at the relay; the nested relay dispatch passes through."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    rail.skills = [SimpleNamespace(include_tools=["tool_a"])]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)
    session = _SessionState("s1")

    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall

    ctx = AgentCallbackContext(
        agent=None,
        inputs=ToolCallInputs(
            tool_call=ToolCall(id="c1", type="function", name="mcp_srv_tool_a", arguments="{}"),
            tool_name="mcp_srv_tool_a",
            tool_args={},
        ),
        session=session,
    )
    await rail.before_tool_call(ctx)
    # Execution is skipped and the model gets a normal, guiding error.
    assert ctx.extra.get("_skip_tool") is True
    assert ctx.inputs.tool_result["success"] is False
    assert "tool_call" in ctx.inputs.tool_msg.content

    # Base tools are untouched.
    ctx2 = AgentCallbackContext(
        agent=None,
        inputs=ToolCallInputs(
            tool_call=ToolCall(id="c2", type="function", name="read_file", arguments="{}"),
            tool_name="read_file",
            tool_args={},
        ),
        session=session,
    )
    await rail.before_tool_call(ctx2)
    assert ctx2.extra.get("_skip_tool") is None

    # Nested relay dispatch (flag set) passes the interception.
    ctx3 = AgentCallbackContext(
        agent=None,
        inputs=ToolCallInputs(
            tool_call=ToolCall(id="c3", type="function", name="mcp_srv_tool_a", arguments="{}"),
            tool_name="mcp_srv_tool_a",
            tool_args={},
        ),
        session=session,
        extra={_SKILL_RELAY_NESTED_KEY: True},
    )
    await rail.before_tool_call(ctx3)
    assert ctx3.extra.get("_skip_tool") is None


@pytest.mark.level1
@pytest.mark.asyncio
async def test_relay_dispatches_through_ability_manager(tmp_path: Path):
    """The relay forwards to ability_manager.execute with a nested ToolCall
    and relays the target's rendered text."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    rail.skills = [SimpleNamespace(include_tools=["tool_a"])]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)
    session = _SessionState("s1")
    session.update_state(
        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps({"alpha": ["mcp_srv_tool_a"]})}
    )

    ctx = _relay_call_ctx(
        session, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")}
    )
    result = await rail._relay_skill_tool("mcp_srv_tool_a", {"a": 1}, session, ctx)
    assert result.success is True
    am = ctx.agent.ability_manager
    # The nested call targets the real tool name with serialized args.
    assert am.executed.name == "mcp_srv_tool_a"
    assert json.loads(am.executed.arguments) == {"a": 1}
    # The target's rendered text rides the RelayedToolOutput.
    assert result.rendered_text == "relay-done"

    # Unregistered name -> error, not a crash.
    missing = await rail._relay_skill_tool("mcp_srv_nothere", {}, session, ctx)
    assert missing.success is False


@pytest.mark.level1
def test_tool_call_relay_registered_and_uninited():
    """Governance-enabled rails register the tool_call relay at init and
    remove it on uninit."""
    local = _LocalTool("my_local_tool")
    am = AbilityManager(owner_id="test-agent")
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", skill_tools=[local])
    agent = _fake_agent(am)
    rail.init(agent)
    assert am.get("tool_call") is not None
    assert "tool_call" in rail._owned_skill_tool_cards

    rail.uninit(agent)
    assert am.get("tool_call") is None

    # Non-governed rails do not register the relay.
    am2 = AbilityManager(owner_id="test-agent")
    plain = SkillUseRail(skills_dir="./nowhere", skill_mode="all")
    plain.init(_fake_agent(am2))
    assert am2.get("tool_call") is None


@pytest.mark.level1
@pytest.mark.asyncio
async def test_ensure_retry_recovers_and_materializes_cards(monkeypatch, tmp_path: Path):
    """F5: a transient listing failure at before_invoke, recovered by the
    before_model_call retry, must still materialize the MCP cards — the
    ensure-widened signal cannot be swallowed by the prompt-sync path."""
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()
    attempts = {"list": 0}

    async def fake_add(server_config, tag=None, **kwargs):
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        attempts["list"] += 1
        if attempts["list"] == 1:
            raise RuntimeError("transient cold start")
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    am = AbilityManager(owner_id="test-agent")
    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: None,
            add_mcp_server=fake_add,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    rail = SkillUseRail(
        skills_dir=str(tmp_path), skill_mode="all", mcp_servers=[mcp_config]
    )
    rail.init(_fake_agent(am))
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=None)

    # before_invoke: registration succeeds but the listing fails —
    # fail-closed, retry armed, no cards materialized.
    await rail.before_invoke(ctx)
    assert rail._mcp_registration_done is False
    assert am.get("mcp_srv_tool_a") is None

    # before_model_call (no builder → the early-return path): the retry
    # recovers, the ensure-widened signal fires, cards materialize.
    await rail.before_model_call(ctx)
    assert rail._mcp_registration_done is True
    names = [t.name for t in await am.list_tool_info()]
    assert "mcp_srv_tool_a" in names


@pytest.mark.level1
@pytest.mark.asyncio
async def test_relay_reports_failure_for_raising_tool_and_dict_rejection():
    """F3: the relay must not misreport failures as success — a raising tool
    (None result + error message), a rail's dict rejection, and a multimodal
    payload all follow ProgressiveToolRail._call_discovered_tool's contract."""
    rail = SkillUseRail(
        skills_dir="./nowhere", skill_mode="all", mcp_servers=[_fake_mcp_config()]
    )
    rail.skills = [SimpleNamespace(include_tools=["tool_a"])]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    session = _SessionState("s1")
    session.update_state(
        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps({"alpha": ["mcp_srv_tool_a"]})}
    )

    def _ctx_with(result, content):
        from openjiuwen.core.foundation.llm.schema.message import ToolMessage
        from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall

        class _Am:
            def get(self, name):
                return ToolCard(id="x", name=name)

            async def execute(self, ctx, tool_call, session, parallel_tool_calls=False):
                return [(result, ToolMessage(content=content, tool_call_id=tool_call.id))]

        return AgentCallbackContext(
            agent=SimpleNamespace(ability_manager=_Am()),
            inputs=ToolCallInputs(
                tool_call=ToolCall(id="c1", type="function", name="tool_call", arguments="{}"),
                tool_name="tool_call",
                tool_args={"name": "x"},
            ),
            session=session,
        )

    # Raising tool without a resilience rail: (None, error message) → failure.
    raised = await rail._relay_skill_tool(
        "mcp_srv_tool_a", {}, session,
        _ctx_with(None, "Tool execution error: boom!"),
    )
    assert raised.success is False
    assert "boom" in str(raised.error)

    # Rail rejection dict: {"error": ..., "success": False} → failure.
    rejected = await rail._relay_skill_tool(
        "mcp_srv_tool_a", {}, session,
        _ctx_with({"error": "blocked by policy", "success": False}, "blocked by policy"),
    )
    assert rejected.success is False
    assert "blocked" in str(rejected.error)

    # Multimodal payload hoisted to the top level of the relayed data.
    mm = ToolOutput(success=True, data={"multimodal": [{"type": "image", "url": "https://x/a.png"}]})
    ok = await rail._relay_skill_tool(
        "mcp_srv_tool_a", {}, session,
        _ctx_with(mm, "image result"),
    )
    assert ok.success is True
    assert ok.data["multimodal"] == [{"type": "image", "url": "https://x/a.png"}]
    assert "multimodal" not in (ok.data["result"].data or {})


@pytest.mark.level1
@pytest.mark.asyncio
async def test_lease_protects_reused_server_from_creators_release(monkeypatch):
    """F4: a rail that reuses an existing server_id takes a lease; the
    creator's uninit must not remove the registration while the reuser
    still runs."""
    from openjiuwen.core.runner import Runner

    mcp_config = _fake_mcp_config()
    removed = {"ids": []}

    async def fake_add(server_config, tag=None, **kwargs):
        return SimpleNamespace(is_err=lambda: False)

    async def fake_remove(server_id=None, **kwargs):
        removed["ids"].append(server_id)
        return SimpleNamespace(is_err=lambda: False)

    async def fake_infos(server_id=None, **kwargs):
        return [SimpleNamespace(name="tool_a", description="d", parameters={})]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: mcp_config,  # already registered
            add_mcp_server=fake_add,
            remove_mcp_server=fake_remove,
            get_mcp_tool_infos=fake_infos,
        ),
    )

    # rail1 created it earlier (simulate: fresh registration path once).
    monkeypatch.setattr(
        Runner, "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: None,  # not yet registered
            add_mcp_server=fake_add,
            remove_mcp_server=fake_remove,
            get_mcp_tool_infos=fake_infos,
        ),
    )
    creator = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    await creator._ensure_skill_mcp_servers(SimpleNamespace(agent=None))
    assert creator._mcp_resource_added == {"srv"}

    # rail2 reuses the same server_id (identity match).
    monkeypatch.setattr(
        Runner, "resource_mgr",
        SimpleNamespace(
            get_mcp_server_config=lambda server_id: mcp_config,  # now registered
            add_mcp_server=fake_add,
            remove_mcp_server=fake_remove,
            get_mcp_tool_infos=fake_infos,
        ),
    )
    reuser = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    await reuser._ensure_skill_mcp_servers(SimpleNamespace(agent=None))
    assert reuser._mcp_resource_added == set()  # reuser, not creator

    # The creator tears down first: the lease keeps the registration alive.
    creator.uninit(_fake_agent(None))
    for _ in range(3):
        await asyncio.sleep(0)
    assert removed["ids"] == []  # lease held by the reuser blocks removal
    # The reuser can still resolve tools against the shared registration.
    tools = await reuser.get_skill_mcp_tools(None)
    assert [t.card.name for t in tools] == [] or tools == []  # pool via resource fakes

    # The reuser tears down last: now the registration is removed.
    reuser.uninit(_fake_agent(None))
    for _ in range(3):
        await asyncio.sleep(0)
    await reuser.release_skill_mcp_servers()
    assert removed["ids"] == ["srv"]


@pytest.mark.level1
@pytest.mark.asyncio
async def test_fork_for_agent_carries_governance_sources(tmp_path: Path):
    """F1: a forked rail keeps mcp_servers and skill_tools — a subagent's
    skill-gated tool config must not be silently dropped."""
    local = _LocalTool("my_local_tool")
    mcp_config = _fake_mcp_config()
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[mcp_config],
        skill_tools=[local],
    )

    forked = rail.fork_for_agent()
    assert forked is not rail
    assert [c.server_id for c in forked._mcp_servers] == ["srv"]
    assert [type(t) for t in forked._skill_tool_instances] == [_LocalTool]
    assert forked._skill_tool_instance_names == {"my_local_tool"}

    # The resolver form carries over as a shared callable.
    async def resolver(tool_name, session):
        return []

    resolver_rail = SkillUseRail(
        skills_dir=str(tmp_path), skill_mode="all", skill_tools=resolver
    )
    forked2 = resolver_rail.fork_for_agent()
    assert forked2._skill_tool_resolver is resolver


@pytest.mark.level1
@pytest.mark.asyncio
async def test_disclosure_falls_back_to_tool_msg_when_result_missing(tmp_path: Path):
    """Success follows the framework convention: tool_result missing but the
    tool message content does not look like an error still discloses."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    session = _SessionState("s1")
    inputs = ToolCallInputs(
        tool_name="skill_tool",
        tool_args={"skill_name": "alpha"},
        tool_msg=SimpleNamespace(content="---\nname: alpha\n---\nbody"),
    )
    await rail.after_tool_call(
        AgentCallbackContext(agent=None, inputs=inputs, session=session)
    )
    assert _disclosed(session) == {"mcp_srv_tool_a"}

    # An error-prefixed tool message without a result stays undisclosed.
    session2 = _SessionState("s2")
    inputs2 = ToolCallInputs(
        tool_name="skill_tool",
        tool_args={"skill_name": "alpha"},
        tool_msg=SimpleNamespace(content="Skill not found: alpha"),
    )
    await rail.after_tool_call(
        AgentCallbackContext(agent=None, inputs=inputs2, session=session2)
    )
    assert _disclosed(session2) == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_session_disclosure_is_never_mirrored_into_fallback(tmp_path: Path):
    """A session's disclosure must not leak into sessionless runs.

    ``_save_disclosed_map`` mirrors the load-side authority rule: sessions
    with ``get_state`` persist through ``update_state`` only; the in-process
    fallback is written exclusively for sessionless runs.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    # A session-backed disclosure leaves the fallback table untouched...
    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a"}
    assert rail._disclosed_without_session == {}

    # ...so a later sessionless run on the same rail sees nothing.
    assert rail._get_disclosed_tool_names(None) == set()

    # A sessionless disclosure still works through the fallback table.
    rail._save_disclosed_map(None, {"alpha": ["mcp_srv_tool_a"]})
    assert rail._get_disclosed_tool_names(None) == {"mcp_srv_tool_a"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_disclosure_reads_live_include_tools_not_session_snapshot(tmp_path: Path):
    """Mid-session SKILL.md edits must reach disclosure, not just the allowlist.

    The session baseline is a start-of-session snapshot while the allowlist
    follows the live view; disclosure must read the live include_tools so the
    two cannot diverge.
    """
    from openjiuwen.core.single_agent.skills.skill_manager import Skill as SkillModel

    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a tool_b")
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    live_skill = await rail._load_skill(skill_dir, 0.0)
    assert live_skill.include_tools == ["tool_a", "tool_b"]
    rail.skills = [live_skill]
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}

    # A session started before the edit persisted the stale snapshot.
    stale_skill = SkillModel(
        name="alpha",
        description="stale snapshot",
        directory=live_skill.directory,
        include_tools=["tool_a"],
    )
    session = _SessionState("s1")
    rail._save_session_baseline(session, [stale_skill])

    # The lookup prefers the live view, not the session snapshot.
    found = rail._find_skill_for_disclosure("alpha", session)
    assert found is live_skill
    assert found.include_tools == ["tool_a", "tool_b"]

    # And an activation discloses the live list, matching the live allowlist.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a", "mcp_srv_tool_b"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_known_empty_server_governs_nothing_unknown_stays_prefix_gated():
    """Empty-but-known vs never-loaded tool names must not be conflated.

    A server whose names are known to be empty governs nothing (its
    allowlist admits nothing anyway; prefix-matching would hide unrelated
    tools that merely share the prefix). A server whose names were never
    loaded keeps the conservative prefix match.
    """
    mcp_config = McpServerConfig(
        server_id="srv", server_name="srv",
        server_path="http://x/s", client_type="streamable-http",
    )

    # Known-empty: an unrelated tool sharing the prefix passes untouched.
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    rail._mcp_underlying_names["srv"] = set()
    _skip_mcp_registration(rail)
    session = _SessionState("s1")
    ctx = _tools_ctx(["skill_tool", "mcp_srv_extra_tool_x"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool", "mcp_srv_extra_tool_x"]

    # Never-loaded (no entry): the conservative prefix match still applies.
    rail2 = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    _skip_mcp_registration(rail2)
    ctx2 = _tools_ctx(["skill_tool", "mcp_srv_extra_tool_x"], session)
    await rail2.before_model_call(ctx2)
    assert [t.name for t in ctx2.inputs.tools] == ["skill_tool"]


@pytest.mark.level1
@pytest.mark.asyncio
async def test_resolver_form_filters_and_normalizes_names(tmp_path: Path):
    """The resolver is the candidate pool; MCP underlying names get prefixed."""

    async def resolver(tool_name: str, session) -> List[Any]:
        if tool_name == "tool_b":
            return []  # outside the pool: stays undisclosed
        return [SimpleNamespace(card=SimpleNamespace(name=tool_name))]

    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        skill_tools=resolver,
    )
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}
    names = await rail._resolve_disclosure_names(["tool_a", "tool_b"], None)
    # tool_a's underlying name is normalized onto the model-facing name so
    # the per-call filter can reveal it again.
    assert names == ["mcp_srv_tool_a"]


@pytest.mark.level1
@pytest.mark.asyncio
async def test_instance_form_discloses_by_registered_name(tmp_path: Path):
    local = _LocalTool("my_local_tool")
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        skill_tools=[local],
    )
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}
    names = await rail._resolve_disclosure_names(["tool_a", "my_local_tool", "tool_b"], None)
    assert names == ["my_local_tool", "mcp_srv_tool_a", "mcp_srv_tool_b"]
    assert rail._skill_tool_instance_names == {"my_local_tool"}


# ---------------------------------------------------------------------------
# Per-call visibility filtering and revocation
# ---------------------------------------------------------------------------


@pytest.mark.level1
@pytest.mark.asyncio
async def test_governed_tools_never_enter_array_and_relay_gates(tmp_path: Path):
    """Relay mode: the array is constant (cache-stable) and the relay gates.

    Governed tools are removed from the model-facing array before AND after
    disclosure; per-session authorization is the relay's job — rejected
    before activation, accepted after."""
    local = _LocalTool("my_local_tool")
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        skill_tools=[local],
    )
    rail.skills = [SimpleNamespace(include_tools=["tool_a", "my_local_tool"])]
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}
    _skip_mcp_registration(rail)
    session = _SessionState("s1")

    all_tools = ["skill_tool", "read_file", "my_local_tool",
                 "mcp_srv_tool_a", "mcp_srv_tool_b"]

    # Nothing disclosed: governed tools stay out of the array.
    ctx = _tools_ctx(all_tools, session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool", "read_file"]

    # After disclosure the array is UNCHANGED — the static tools list is
    # constant across the conversation (prompt-cache friendly).
    session.update_state(
        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps({"alpha": ["mcp_srv_tool_a", "my_local_tool"]})}
    )
    ctx = _tools_ctx(all_tools, session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool", "read_file"]

    # The relay gates instead: disclosed names dispatch, others are rejected.
    ok = await _relay(rail, "mcp_srv_tool_a", session, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")})
    assert ok.success is True
    denied = await _relay(rail, "mcp_srv_tool_b", session)
    assert denied.success is False
    assert "not authorized" in denied.error


@pytest.mark.level1
@pytest.mark.asyncio
async def test_fresh_session_does_not_inherit_disclosure_from_other_sessions(tmp_path: Path):
    """Session-backed state is authoritative: a session that never disclosed
    sees nothing, even after another session on the same rail did."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    session_a = _SessionState("a")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session_a))
    assert _disclosed(session_a) == {"mcp_srv_tool_a"}

    # Session B has its own (empty) state: the tool must stay hidden.
    session_b = _SessionState("b")
    ctx = _tools_ctx(["skill_tool", "mcp_srv_tool_a"], session_b)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]


@pytest.mark.level1
@pytest.mark.asyncio
async def test_filter_rebinds_and_relay_accepts_after_disclosure():
    """Lock two contracts of the visibility filter:

    1. **No in-place trimming.** The caller-owned list handed to
       ``ModelCallInputs`` must never be mutated in place. The react agent
       itself passes a fresh ``list(tools)`` copy per model step, but a caller
       that reuses its own list object must stay safe too — so the first step
       below passes the list *directly* (not a copy), and an in-place trim
       shows up as the caller's list losing its tools.
    2. **Relay authorization survives between model steps.** A tool
       disclosed between two model steps is accepted by the relay on the
       very next call, while the array stays constant.
    """
    mcp_config = McpServerConfig(
        server_id="srv", server_name="srv",
        server_path="http://x/s", client_type="streamable-http",
    )
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", mcp_servers=[mcp_config])
    rail.skills = [SimpleNamespace(include_tools=["tool_a"])]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    class T:
        def __init__(self, n):
            self.name = n

    loop_tools = [T("skill_tool"), T("mcp_srv_tool_a")]
    snapshot = [t.name for t in loop_tools]
    session = _SessionState("s1")

    # Model step 1 — the strictest caller hands over its own list object
    # (the very object the filter receives), not a defensive copy. The
    # governed tool is kept out of the model call...
    ctx = AgentCallbackContext(
        agent=None, inputs=ModelCallInputs(tools=loop_tools), session=session
    )
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    # ...while the caller-owned list stays exactly as it was: this assert is
    # the real in-place-trimming guard, and it only bites because the filter
    # received this exact object above.
    assert [t.name for t in loop_tools] == snapshot

    # Disclosure lands between the two model steps.
    session.update_state(
        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps({"alpha": ["mcp_srv_tool_a"]})}
    )

    # Model step 2 — the react agent's actual discipline: a fresh copy taken
    # from the same loop-level list; the array is STILL constant...
    ctx2 = AgentCallbackContext(
        agent=None, inputs=ModelCallInputs(tools=list(loop_tools)), session=session
    )
    await rail.before_model_call(ctx2)
    assert [t.name for t in ctx2.inputs.tools] == ["skill_tool"]
    # ...and the relay now dispatches the disclosed tool.
    result = await _relay(
        rail, "mcp_srv_tool_a", session, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")}
    )
    assert result.success is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_prefix_extending_server_name_is_not_caught_by_filter():
    """An agent-level server whose name extends an owned server's name
    (srv_extra vs srv) must not be caught by the governed-name check."""
    mcp_config = McpServerConfig(
        server_id="srv", server_name="srv",
        server_path="http://x/s", client_type="streamable-http",
    )
    rail = SkillUseRail(
        skills_dir="./nowhere",
        skill_mode="all",
        mcp_servers=[mcp_config],
    )
    # The owned server's tool names are known: membership is exact.
    rail.skills = [SimpleNamespace(include_tools=["tool_a"])]
    rail._mcp_underlying_names["srv"] = {"tool_a"}
    _skip_mcp_registration(rail)

    session = _SessionState("s1")
    ctx = _tools_ctx(
        ["skill_tool", "mcp_srv_extra_tool_x", "mcp_srv_tool_a"], session
    )
    await rail.before_model_call(ctx)
    visible = [t.name for t in ctx.inputs.tools]
    # The agent-level srv_extra tool passes; the owned srv tool stays hidden
    # until its skill is activated.
    assert visible == ["skill_tool", "mcp_srv_extra_tool_x"]

    session.update_state(
        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps({"alpha": ["mcp_srv_tool_a"]})}
    )
    ctx = _tools_ctx(
        ["skill_tool", "mcp_srv_extra_tool_x", "mcp_srv_tool_a"], session
    )
    await rail.before_model_call(ctx)
    # Even after disclosure the owned tool stays out of the array; the relay
    # is the execution path.
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool", "mcp_srv_extra_tool_x"]
    result = await _relay(
        rail, "mcp_srv_tool_a", session, cards={"mcp_srv_tool_a": ToolCard(id="x", name="mcp_srv_tool_a")}
    )
    assert result.success is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_complete_revokes_disclosure(tmp_path: Path):
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a"}

    set_current_skill_name("alpha", session=session)
    await rail.after_tool_call(
        _tool_call_ctx({}, session, tool_name="skill_complete")
    )
    assert _disclosed(session) == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_cross_invoke_skill_complete_revokes_without_reactivation(tmp_path: Path):
    """skill_complete in a later invoke still revokes.

    The attribution key is cleared at every after_invoke, so the revoke must
    read the skill name from the skill_complete call's arguments when the
    activation happened in an earlier invoke.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    session = _SessionState("s1")

    # Invoke 1: activation discloses; the invoke ends and clears attribution.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a"}
    await rail.after_invoke(SimpleNamespace(session=session))
    assert get_current_skill_name(session) is None
    # Session-backed disclosure SURVIVES the invoke boundary — the revoke
    # below must be doing the revoking, not the boundary.
    assert _disclosed(session) == {"mcp_srv_tool_a"}

    # Invoke 2: skill_complete names the skill (no re-activation) — the
    # disclosure is still revoked despite the cleared attribution.
    await rail.after_tool_call(
        _tool_call_ctx('{"skill_name": "alpha"}', session, tool_name="skill_complete")
    )
    assert _disclosed(session) == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_empty_args_skill_complete_revokes_all_disclosures(tmp_path: Path):
    """Empty-args cross-invoke skill_complete fails closed.

    An unresolvable skill_complete with live disclosures revokes **all** of
    them: skill_complete is an explicit "the skill work is over" signal, and
    leaving gated tools visible after it would be a leak; re-activating a
    skill re-discloses its tools, so over-revoking is cheap to recover from.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    alpha_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    beta_dir = _write_skill_with_include_tools(tmp_path, "beta", "tool_b")
    alpha = await rail._load_skill(alpha_dir, 0.0)
    beta = await rail._load_skill(beta_dir, 0.0)
    rail.skills = [alpha, beta]
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_invoke(SimpleNamespace(session=session))  # attribution cleared
    # Disclosure survives the boundary; the revoke below is not vacuous.
    assert _disclosed(session) == {"mcp_srv_tool_a"}

    # Single disclosed skill: revoked.
    await rail.after_tool_call(_tool_call_ctx({}, session, tool_name="skill_complete"))
    assert _disclosed(session) == set()

    # Multiple disclosed skills: all revoked (fail closed), not kept.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "beta"}, session))
    await rail.after_invoke(SimpleNamespace(session=session))
    # Both survive the boundary before the empty-args complete.
    assert _disclosed(session) == {"mcp_srv_tool_a", "mcp_srv_tool_b"}
    await rail.after_tool_call(_tool_call_ctx({}, session, tool_name="skill_complete"))
    assert _disclosed(session) == set()

    # A resolvable skill_complete (named skill) still revokes only that skill.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "beta"}, session))
    await rail.after_tool_call(
        _tool_call_ctx('{"skill_name": "alpha"}', session, tool_name="skill_complete")
    )
    assert _disclosed(session) == {"mcp_srv_tool_b"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_complete_reads_skill_name_from_tool_msg_metadata(tmp_path: Path):
    """The framework lifecycle convention also carries skill_name in the tool
    message metadata; the revoke honors it."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_invoke(SimpleNamespace(session=session))
    # Disclosure survives the boundary; the revoke below is not vacuous.
    assert _disclosed(session) == {"mcp_srv_tool_a"}

    inputs = ToolCallInputs(
        tool_name="skill_complete",
        tool_args={},
        tool_result=SimpleNamespace(success=True),
        tool_msg=SimpleNamespace(metadata={"skill_name": "alpha"}),
    )
    await rail.after_tool_call(
        AgentCallbackContext(agent=None, inputs=inputs, session=session)
    )
    assert _disclosed(session) == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_resolver_candidates_must_be_governable(tmp_path: Path):
    """The resolver contract admits only candidates the rail can gate.

    Foreign names (agent-level tools, other rails' servers) are dropped with
    a warning: they are unconditionally visible anyway, so disclosing them
    would pretend a gating that never happens.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
        skill_tools=lambda tool_name, session: [
            SimpleNamespace(card=SimpleNamespace(name="agent_level_tool")),
            SimpleNamespace(card=SimpleNamespace(name=tool_name)),
        ],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    # "agent_level_tool" is dropped; the owned underlying name is normalized
    # and kept.
    names = await rail._resolve_disclosure_names(skill.include_tools, None)
    assert names == ["mcp_srv_tool_a"]

    # The disclosure map records only governable names.
    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_resolver_prefix_colliding_foreign_name_is_rejected(tmp_path: Path):
    """A name that merely shares the owned server's prefix is not governable.

    Validation and the per-call filter must agree on "governable": the filter
    gates only the owned servers' *actually listed* names, so a foreign
    ``mcp_srv_extra_*`` tool (an agent-level ``srv_extra`` server next to the
    owned ``srv``) must be rejected at validation instead of entering the
    disclosure map as a no-op that pretends the skill gated it.
    """
    mcp_config = McpServerConfig(
        server_id="srv", server_name="srv",
        server_path="http://x/s", client_type="streamable-http",
    )
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[mcp_config],
        skill_tools=lambda tool_name, session: ["mcp_srv_extra_lookup", "mcp_srv_tool_a"],
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    # Owned srv's names are loaded: exact semantics apply.
    rail._mcp_underlying_names["srv"] = {"tool_a"}

    names = await rail._resolve_disclosure_names(skill.include_tools, None)
    # The prefix-colliding foreign name is dropped; the exact owned name kept.
    assert names == ["mcp_srv_tool_a"]

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a"}

    # Names-never-loaded window: both validation and the filter fall back to
    # the prefix (fail-closed), so the colliding name is gated consistently.
    rail2 = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[mcp_config],
        skill_tools=lambda tool_name, session: ["mcp_srv_extra_lookup"],
    )
    rail2.skills = [skill]
    _skip_mcp_registration(rail2)  # keep the "names never loaded" window
    assert rail2._is_governable_skill_tool_name("mcp_srv_extra_lookup") is True
    session2 = _SessionState("s2")
    ctx = _tools_ctx(["skill_tool", "mcp_srv_extra_lookup"], session2)
    await rail2.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]


# ---------------------------------------------------------------------------
# Allowlist candidate-pool cap
# ---------------------------------------------------------------------------


class _RecordingAbilityManager:
    """Ability manager double that records set_mcp_tool_allowlist calls."""

    def __init__(self):
        self.allowlists: Dict[str, set] = {}
        self.registered: Dict[str, Any] = {}
        # Optional scripted result for the McpServerConfig add() path.
        self.add_result = None

    def get(self, name: str):
        return self.registered.get(name)

    def set_mcp_tool_allowlist(self, mcp_config, tool_names):
        self.allowlists[mcp_config.server_id] = set(tool_names or [])

    def add(self, ability):
        if self.add_result is not None:
            return self.add_result
        server_name = getattr(ability, "server_name", None)
        if server_name is not None:
            self.registered[server_name] = ability
        return SimpleNamespace(added=True)

    def add_ability(self, card, instance):
        self.registered[card.name] = card
        return SimpleNamespace(added=True)

    def remove_ability(self, name: str):
        return self.registered.pop(name, None)


@pytest.mark.level1
def test_allowlist_is_include_tools_union(tmp_path: Path):
    """The allowlist is the include_tools union intersected with the server's
    tool names; an empty union (no skill declares anything) permits nothing."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    rail.skills = [
        SimpleNamespace(include_tools=["tool_a", "tool_b"]),
        SimpleNamespace(include_tools=["tool_b", "tool_c"]),
    ]
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b", "tool_c", "other"}
    am = _RecordingAbilityManager()
    rail._governance_ability_manager = am

    rail._sync_governance_allowlist()
    # union {a,b,c} ∩ server tools {a,b,c,other}
    assert am.allowlists["srv"] == {"tool_a", "tool_b", "tool_c"}

    rail.skills = []  # no skill declares include_tools: nothing is allowed
    rail._sync_governance_allowlist()
    assert am.allowlists["srv"] == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_get_skill_mcp_tools_fetches_owned_servers(monkeypatch):
    """The resolver's pool entry point pulls instances from the resource layer."""
    from openjiuwen.core.runner import Runner

    async def fake_get_mcp_tool(name, server_id, *, session=None, **kwargs):
        assert name is None and server_id == "srv"
        return [SimpleNamespace(card=SimpleNamespace(name="tool_a"))]

    monkeypatch.setattr(
        Runner, "resource_mgr", SimpleNamespace(get_mcp_tool=fake_get_mcp_tool)
    )
    rail = SkillUseRail(
        skills_dir="./nowhere",
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    tools = await rail.get_skill_mcp_tools(session=None)
    assert [t.card.name for t in tools] == ["tool_a"]

    # No owned servers: the pool is empty without touching the resource layer.
    empty_rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all")
    assert await empty_rail.get_skill_mcp_tools(session=None) == []


@pytest.mark.level1
@pytest.mark.asyncio
async def test_multiple_skills_disclose_union_and_revoke_independently(tmp_path: Path):
    """Disclosures accumulate across skills; skill_complete revokes only its own."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
        mcp_servers=[_fake_mcp_config()],
    )
    alpha_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    beta_dir = _write_skill_with_include_tools(tmp_path, "beta", "tool_b")
    alpha = await rail._load_skill(alpha_dir, 0.0)
    beta = await rail._load_skill(beta_dir, 0.0)
    rail.skills = [alpha, beta]
    rail._mcp_underlying_names["srv"] = {"tool_a", "tool_b"}

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "beta"}, session))
    assert _disclosed(session) == {"mcp_srv_tool_a", "mcp_srv_tool_b"}

    # Completing alpha revokes only alpha's tools; beta's stay disclosed.
    set_current_skill_name("alpha", session=session)
    await rail.after_tool_call(_tool_call_ctx({}, session, tool_name="skill_complete"))
    assert _disclosed(session) == {"mcp_srv_tool_b"}


# ---------------------------------------------------------------------------
# init / uninit ownership
# ---------------------------------------------------------------------------


def _fake_agent(ability_manager: Any) -> SimpleNamespace:
    return SimpleNamespace(
        ability_manager=ability_manager,
        system_prompt_builder=SimpleNamespace(
            language="cn",
            remove_section=lambda *a, **k: None,
            add_section=lambda *a, **k: None,
        ),
        card=SimpleNamespace(id="test-agent"),
        prompt_attachment_manager=None,
    )


@pytest.mark.level1
def test_init_registers_instance_tools_and_uninit_removes_them():
    local = _LocalTool("my_local_tool")
    rail = SkillUseRail(
        skills_dir="./nowhere",
        skill_mode="all",
        skill_tools=[local],
    )
    am = AbilityManager(owner_id="test-agent")
    agent = _fake_agent(am)

    rail.init(agent)
    assert am.get("my_local_tool") is not None
    assert "my_local_tool" in rail._owned_skill_tool_cards

    rail.uninit(agent)
    assert am.get("my_local_tool") is None
    assert not rail._owned_skill_tool_cards


@pytest.mark.level1
def test_init_skips_governance_for_servers_registered_by_config_mcps():
    """A server already registered (config.mcps / another rail) keeps its
    unconditional visibility: this rail never clamps a shared registration."""
    mcp_config = _fake_mcp_config()
    am = AbilityManager(owner_id="test-agent")
    am.add(mcp_config)  # simulate _register_pending_mcps having run first

    rail = SkillUseRail(
        skills_dir="./nowhere",
        skill_mode="all",
        mcp_servers=[mcp_config],
    )
    rail.init(_fake_agent(am))
    assert rail._mcp_servers == []
    assert rail._mcp_ability_added == set()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_agent_level_mcps_coexist_with_rail_governed_server(monkeypatch, tmp_path: Path):
    """Agent-level ``mcps`` tools stay unconditionally visible while the
    rail-owned server's tools are gated: the two layers are orthogonal."""
    from openjiuwen.core.runner import Runner

    server_a = McpServerConfig(
        server_id="agent_srv", server_name="agent_srv",
        server_path="http://x/a", client_type="streamable-http",
    )
    server_b = McpServerConfig(
        server_id="srv", server_name="srv",
        server_path="http://x/b", client_type="streamable-http",
    )
    underlying = {"agent_srv": ["agent_tool"], "srv": ["gated_tool"]}

    async def fake_infos(server_id=None, **kwargs):
        return [
            SimpleNamespace(name=n, description=f"desc {n}", parameters={})
            for n in underlying.get(server_id, [])
        ]

    monkeypatch.setattr(
        Runner, "resource_mgr", SimpleNamespace(get_mcp_tool_infos=fake_infos)
    )

    am = AbilityManager(owner_id="test-agent")
    am.add(server_a)  # simulate create_deep_agent's _register_pending_mcps

    rail = SkillUseRail(
        skills_dir=str(tmp_path), skill_mode="all", mcp_servers=[server_b]
    )
    rail.init(_fake_agent(am))
    _skip_mcp_registration(rail)  # resource state is seeded by hand below

    # No skill declared include_tools yet: agent-level tools are listed,
    # the rail-owned server contributes nothing (empty allowlist).
    names = [t.name for t in await am.list_tool_info()]
    assert "mcp_agent_srv_agent_tool" in names
    assert not any(n.startswith("mcp_srv_") for n in names)

    # A real skill listing the gated tool lands on disk; the task-loop path
    # discovers it inside before_model_call (no before_invoke), which widens
    # the allowlist and materializes the MCP card.
    _write_skill_with_include_tools(tmp_path, "alpha", "gated_tool")
    rail._mcp_underlying_names["srv"] = {"gated_tool"}

    session = _SessionState("s1")
    scan_ctx = AgentCallbackContext(
        agent=None, inputs=ModelCallInputs(tools=[]), session=session
    )
    await rail.before_model_call(scan_ctx)
    tools = await am.list_tool_info()
    assert "mcp_srv_gated_tool" in [t.name for t in tools]

    # The per-call filter keeps the gated tool hidden until disclosure;
    # agent tools pass untouched.
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=tools), session=session)
    await rail.before_model_call(ctx)
    visible = [t.name for t in ctx.inputs.tools]
    assert "mcp_agent_srv_agent_tool" in visible
    assert "mcp_srv_gated_tool" not in visible

    # After disclosure: agent tools stay visible, the gated tool stays out
    # of the array, and the relay dispatches it — coexistence, no interference.
    session.update_state(
        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps({"alpha": ["mcp_srv_gated_tool"]})}
    )
    tools = await am.list_tool_info()
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=tools), session=session)
    await rail.before_model_call(ctx)
    visible = [t.name for t in ctx.inputs.tools]
    assert "mcp_agent_srv_agent_tool" in visible
    assert "mcp_srv_gated_tool" not in visible
    result = await _relay(rail, "mcp_srv_gated_tool", session, cards={"mcp_srv_gated_tool": ToolCard(id="x", name="mcp_srv_gated_tool")})
    assert result.success is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_agent_level_tool_overlapping_skill_tools_stays_gated():
    """A tool registered at agent level whose instance also appears in
    ``skill_tools`` stays governed: listing it there is an explicit gating
    request, and the rail does not re-register (or tear down) the agent-level
    registration."""
    local = _LocalTool("shared_tool")
    am = AbilityManager(owner_id="test-agent")
    am.add_ability(local.card, local)  # simulate agent-level tools=[...]

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", skill_tools=[local])
    rail.init(_fake_agent(am))

    # Ownership stays with the agent-level registration; the name is governed.
    assert "shared_tool" not in rail._owned_skill_tool_cards
    assert rail._skill_tool_instance_names == {"shared_tool"}

    session = _SessionState("s1")
    ctx = _tools_ctx(["shared_tool", "skill_tool"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]

    # uninit must not remove the agent-level registration it does not own.
    rail.uninit(_fake_agent(am))
    assert am.get("shared_tool") is not None


@pytest.mark.level1
@pytest.mark.asyncio
async def test_name_conflicting_foreign_instance_is_not_governed():
    """A different tool already owning the name must not be governed.

    Governing it would show the model the passed-in instance's schema (the
    activation appendix and the governed sets derive from
    ``_skill_tool_instances``) while the relay dispatches the existing
    ability — the model would call one tool with another's contract, and
    direct calls would be blocked in favor of that mismatch. The name is
    dropped from governance instead: the existing owner keeps its
    unconditional visibility, schema and execution stay consistent."""
    mine = _LocalTool("shared_tool")       # schema A, never executes
    foreign = _LocalTool("shared_tool")     # registered first, different card
    am = AbilityManager(owner_id="test-agent")
    am.add_ability(foreign.card, foreign)   # simulate an agent-level tool

    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all", skill_tools=[mine])
    rail.init(_fake_agent(am))

    # The conflicting name is dropped from every governed surface.
    assert rail._skill_tool_instance_names == set()
    assert mine not in rail._skill_tool_instances

    # Not governed: the filter leaves it in the model-facing array.
    session = _SessionState("s1")
    ctx = _tools_ctx(["shared_tool", "skill_tool"], session)
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["shared_tool", "skill_tool"]

    # Not relay-gated either: even a forged disclosure map entry gains
    # nothing, and the relay would execute the *foreign* tool — which is
    # exactly the mismatch the drop prevents.
    session.update_state(
        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps({"alpha": ["shared_tool"]})}
    )
    denied = await _relay(rail, "shared_tool", session, cards={"shared_tool": foreign.card})
    assert denied.success is False

    # The existing owner's registration is untouched.
    assert am.get("shared_tool") is foreign.card
