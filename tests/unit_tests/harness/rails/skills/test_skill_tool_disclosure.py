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
from openjiuwen.harness.rails.skills.skill_use_rail import (
    SkillUseRail,
    _parse_include_tools,
    get_current_skill_name,
    set_current_skill_name,
)
from tests.unit_tests.harness.test_skill_rail import _SessionState





def _fake_mcp_config() -> McpServerConfig:
    return McpServerConfig(
        server_id="srv",
        server_name="srv",
        server_path="http://test/mcp",
        client_type="streamable-http",
    )


def _skip_mcp_registration(rail: SkillUseRail) -> None:
    """No-op: the rail no longer owns MCP servers."""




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


def _skill_ctx(skill_name: str, session: Any, agent: Any = None) -> AgentCallbackContext:
    """An after_tool_call context for a successful root SKILL.md read."""
    inputs = ToolCallInputs(
        tool_name="skill_tool",
        tool_args={"skill_name": skill_name},
        tool_result=SimpleNamespace(success=True, data={"content": "SKILL body"}),
        tool_msg=SimpleNamespace(content="SKILL body"),
    )
    return AgentCallbackContext(agent=agent, inputs=inputs, session=session)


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


class _FakeDisclosureRail:
    """Duck-typed pre-activation protocol double for disclosure tests.

    Implements the protocol surface the rail looks up live
    (``pre_activate_tools`` / ``revoke_pre_activated_tools``) and keeps a
    session-keyed grant ledger (mirroring the real protocol's separate
    ledger storage), so tests assert authorization via ``_disclosed``
    without a real ProgressiveToolRail.
    """

    def __init__(self):
        self.pre_activated: List[tuple] = []  # (skill_name, [names])
        self.revoked: List[Optional[str]] = []  # source (None = all)
        # id(session) -> {source: [names]} — mirrors the real protocol's
        # per-source ledger: revoking one source keeps other sources'
        # grants (and the union authorization).
        self.ledger: Dict[int, Dict[str, List[str]]] = {}

    def pre_activate_tools(self, session, names, *, source, agent=None):
        self.pre_activated.append((source, list(names)))
        if session is None:
            # Protocol rails are session-bound (like tool_search): a
            # sessionless pre-activation grants nothing.
            return []
        per_source = self.ledger.setdefault(id(session), {})
        granted = per_source.setdefault(source, [])
        for name in names:
            if name not in granted:
                granted.append(name)
        return list(names)

    def revoke_pre_activated_tools(self, session, source=None):
        self.revoked.append(source)
        if session is None:
            return []
        key = id(session)
        per_source = self.ledger.get(key, {})
        if source is None:
            removed = sorted({n for names in per_source.values() for n in names})
            self.ledger[key] = {}
        else:
            removed = sorted(set(per_source.pop(source, [])))
        return removed


# Every fake protocol rail mounted by _mounted_disclosure (for _disclosed).
_MOUNTED_PROTOS: List[Any] = []


@pytest.fixture(autouse=True)
def _reset_mounted_protos():
    _MOUNTED_PROTOS.clear()
    yield
    _MOUNTED_PROTOS.clear()


class _DisclosureHost(SimpleNamespace):
    """A minimal host agent whose ``configured_rails`` serves mounted rails.

    The rail looks its protocol rail up LIVE through the host — this host
    carries a mutable list so tests can mount (or hot-swap) rails.
    """

    def __init__(self, ability_manager):
        super().__init__(
            ability_manager=ability_manager,
            system_prompt_builder=SimpleNamespace(
                language="cn",
                remove_section=lambda *a, **k: None,
                add_section=lambda *a, **k: None,
            ),
            card=SimpleNamespace(id="test-agent"),
            prompt_attachment_manager=None,
        )
        self.rails: list = []

    def configured_rails(self):
        return list(self.rails)


def _mounted_disclosure(rail: SkillUseRail, protocol_rail=None) -> Any:
    """Mount a protocol rail on the rail's host (the live-lookup source).

    The fake is registered on the host so the rail's live ``disclosure_rail``
    lookup finds it — exactly the production path.
    """
    proto = protocol_rail if protocol_rail is not None else _FakeDisclosureRail()
    host = getattr(rail, "_disclosure_host", None)
    if not isinstance(host, _DisclosureHost):
        host = _DisclosureHost(getattr(rail, "_governance_ability_manager", None))
    host.rails = [r for r in host.rails if r is not rail] + [rail, proto]
    rail._disclosure_host = host
    _MOUNTED_PROTOS.append(proto)
    return proto


def _disclosed(session: _SessionState) -> set:
    """Names granted on this session across the mounted fake protocols.

    Union of every fake protocol rail's ledger for this session (mirrors
    the real protocol's union authorization); sessionless runs granted
    nothing.
    """
    if session is None:
        return set()
    key = id(session)
    granted: set = set()
    for proto in _MOUNTED_PROTOS:
        for names in proto.ledger.get(key, {}).values():
            granted.update(names)
    return granted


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
async def test_load_skill_always_parses_include_tools(tmp_path: Path):
    """include_tools is always parsed — the agent-level claimed form has no
    rail-owned governance source, so gating the parse on the sources would
    never load the union that turns governance on in the first place."""
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a tool_b")

    plain = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    plain_skill = await plain._load_skill(skill_dir, 0.0)
    assert plain_skill.include_tools == ["tool_a", "tool_b"]

    gated = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    gated_skill = await gated._load_skill(skill_dir, 0.0)
    assert gated_skill.include_tools == ["tool_a", "tool_b"]

    # A skill without the field carries an empty list.
    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    (bare_dir / "SKILL.md").write_text(
        "---\ndescription: bare skill\n---\nbody", encoding="utf-8"
    )
    bare_skill = await plain._load_skill(bare_dir, 0.0)
    assert bare_skill.include_tools == []


# ---------------------------------------------------------------------------
# Disclosure on skill_tool activation
# ---------------------------------------------------------------------------


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_tool_success_discloses_tools(tmp_path: Path):
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a tool_b")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)

    session = _SessionState("s1")
    ctx = _tool_call_ctx({"skill_name": "alpha"}, session)
    await rail.after_tool_call(ctx)

    assert _disclosed(session) == {"tool_a", "tool_b"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_tool_json_string_arguments_disclose(tmp_path: Path):
    """ToolCall.arguments arrives as a raw JSON string; disclosure must parse it."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)

    session = _SessionState("s1")
    ctx = _tool_call_ctx('{"skill_name": "alpha"}', session)
    await rail.after_tool_call(ctx)
    assert _disclosed(session) == {"tool_a"}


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
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]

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
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", None)
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == set()


# ---------------------------------------------------------------------------
# _resolve_disclosure_names: the three skill_tools forms
# ---------------------------------------------------------------------------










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
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)

    args = {"skill_name": "alpha"}
    if relative_file_path is not None:
        args["relative_file_path"] = relative_file_path
    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx(args, session))
    if expect_disclosed:
        assert _disclosed(session) == {"tool_a"}
    else:
        assert _disclosed(session) == set()




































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
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _skip_mcp_registration(rail)

    proto = _mounted_disclosure(rail)
    session = _SessionState("s1")
    # A sessionless call records but grants nothing (the protocol channel is
    # session-bound); a session-backed disclosure lands in the ledger.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, None))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert proto.pre_activated == [
        ("alpha", ["tool_a"]),  # sessionless: recorded, granted nothing
        ("alpha", ["tool_a"]),  # session-backed
    ]
    set_current_skill_name("alpha", session=session)

    await rail.after_invoke(SimpleNamespace(session=session))

    # Attribution dropped...
    assert get_current_skill_name(session) is None
    # ...session-backed disclosure intact (protocol state survives the
    # boundary — it is revoked by skill_complete, not by after_invoke).
    assert _disclosed(session) == {"tool_a"}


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
    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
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
@pytest.mark.asyncio
async def test_concurrent_sessions_are_isolated_by_protocol(tmp_path: Path):
    """Concurrent SESSION-BACKED invokes are isolated by the protocol channel.

    The pre-activation protocol is session-bound (like tool_search): invoke
    A's activation grants tools on A's session only; a concurrent session B
    gets nothing until it activates the skill itself.
    """
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    proto = _mounted_disclosure(rail)

    session_a = _SessionState("a")
    session_b = _SessionState("b")

    # Invoke A activates and pre-activates on its own session.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session_a))
    assert _disclosed(session_a) == {"tool_a"}

    # Session B (concurrent, never activates) sees nothing — no leak.
    assert _disclosed(session_b) == set()

    # B's boundary cleanup must not erase A's still-live grant...
    await rail.after_invoke(SimpleNamespace(session=session_b))
    assert _disclosed(session_a) == {"tool_a"}

    # ...and B activating the skill of its own grants on B only.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session_b))
    assert _disclosed(session_b) == {"tool_a"}
    assert proto.revoked == []

@pytest.mark.level1
@pytest.mark.asyncio
async def test_disclosure_falls_back_to_tool_msg_when_result_missing(tmp_path: Path):
    """Success follows the framework convention: tool_result missing but the
    tool message content does not look like an error still discloses."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)

    session = _SessionState("s1")
    inputs = ToolCallInputs(
        tool_name="skill_tool",
        tool_args={"skill_name": "alpha"},
        tool_msg=SimpleNamespace(content="---\nname: alpha\n---\nbody"),
    )
    await rail.after_tool_call(
        AgentCallbackContext(agent=None, inputs=inputs, session=session)
    )
    assert _disclosed(session) == {"tool_a"}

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
    )
    live_skill = await rail._load_skill(skill_dir, 0.0)
    assert live_skill.include_tools == ["tool_a", "tool_b"]
    rail.skills = [live_skill]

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
    _mounted_disclosure(rail)
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"tool_a", "tool_b"}






@pytest.mark.level1
@pytest.mark.asyncio
async def test_claimed_entries_resolve_to_bare_names(tmp_path: Path):
    """Every include_tools entry claims an agent-level card by its bare
    name (a bare MCP name maps at flagging/pre-activation time); the
    protocol rail's guard is the final admission check."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill = SimpleNamespace(include_tools=["tool_a", "my_local_tool", "tool_b"])
    rail.skills = [skill]
    names = await rail._resolve_disclosure_names(["tool_a", "my_local_tool", "tool_b"], None)
    assert names == ["tool_a", "my_local_tool", "tool_b"]


# ---------------------------------------------------------------------------
# Per-call visibility filtering and revocation
# ---------------------------------------------------------------------------




@pytest.mark.level1
@pytest.mark.asyncio
async def test_fresh_session_does_not_inherit_disclosure_from_other_sessions(tmp_path: Path):
    """Session-backed state is authoritative: a session that never disclosed
    sees nothing, even after another session on the same rail did."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)
    _skip_mcp_registration(rail)

    session_a = _SessionState("a")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session_a))
    assert _disclosed(session_a) == {"tool_a"}

    # Session B has its own (empty) state: it disclosed nothing of its own
    # (the protocol channel is per-session).
    session_b = _SessionState("b")
    assert _disclosed(session_b) == set()






@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_complete_revokes_disclosure(tmp_path: Path):
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"tool_a"}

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
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)

    session = _SessionState("s1")

    # Invoke 1: activation discloses; the invoke ends and clears attribution.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert _disclosed(session) == {"tool_a"}
    await rail.after_invoke(SimpleNamespace(session=session))
    assert get_current_skill_name(session) is None
    # Session-backed disclosure SURVIVES the invoke boundary — the revoke
    # below must be doing the revoking, not the boundary.
    assert _disclosed(session) == {"tool_a"}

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
    )
    alpha_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    beta_dir = _write_skill_with_include_tools(tmp_path, "beta", "tool_b")
    alpha = await rail._load_skill(alpha_dir, 0.0)
    beta = await rail._load_skill(beta_dir, 0.0)
    rail.skills = [alpha, beta]

    session = _SessionState("s1")
    _mounted_disclosure(rail)
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_invoke(SimpleNamespace(session=session))  # attribution cleared
    # Disclosure survives the boundary; the revoke below is not vacuous.
    assert _disclosed(session) == {"tool_a"}

    # Single disclosed skill: revoked.
    await rail.after_tool_call(_tool_call_ctx({}, session, tool_name="skill_complete"))
    assert _disclosed(session) == set()

    # Multiple disclosed skills: all revoked (fail closed), not kept.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "beta"}, session))
    await rail.after_invoke(SimpleNamespace(session=session))
    # Both survive the boundary before the empty-args complete.
    assert _disclosed(session) == {"tool_a", "tool_b"}
    await rail.after_tool_call(_tool_call_ctx({}, session, tool_name="skill_complete"))
    assert _disclosed(session) == set()

    # A resolvable skill_complete (named skill) still revokes only that skill.
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "beta"}, session))
    await rail.after_tool_call(
        _tool_call_ctx('{"skill_name": "alpha"}', session, tool_name="skill_complete")
    )
    assert _disclosed(session) == {"tool_b"}


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_complete_reads_skill_name_from_tool_msg_metadata(tmp_path: Path):
    """The framework lifecycle convention also carries skill_name in the tool
    message metadata; the revoke honors it."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]
    _mounted_disclosure(rail)

    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_invoke(SimpleNamespace(session=session))
    # Disclosure survives the boundary; the revoke below is not vacuous.
    assert _disclosed(session) == {"tool_a"}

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
@pytest.mark.asyncio
async def test_multiple_skills_disclose_union_and_revoke_independently(tmp_path: Path):
    """Disclosures accumulate across skills; skill_complete revokes only its own."""
    rail = SkillUseRail(
        skills_dir=str(tmp_path),
        skill_mode="all",
    )
    alpha_dir = _write_skill_with_include_tools(tmp_path, "alpha", "tool_a")
    beta_dir = _write_skill_with_include_tools(tmp_path, "beta", "tool_b")
    alpha = await rail._load_skill(alpha_dir, 0.0)
    beta = await rail._load_skill(beta_dir, 0.0)
    rail.skills = [alpha, beta]

    session = _SessionState("s1")
    _mounted_disclosure(rail)
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "beta"}, session))
    assert _disclosed(session) == {"tool_a", "tool_b"}

    # Completing alpha revokes only alpha's tools; beta's stay disclosed.
    set_current_skill_name("alpha", session=session)
    await rail.after_tool_call(_tool_call_ctx({}, session, tool_name="skill_complete"))
    assert _disclosed(session) == {"tool_b"}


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
@pytest.mark.asyncio
async def test_protocol_rail_found_late_via_live_lookup(tmp_path: Path):
    """The protocol rail is looked up LIVE through the host, never cached.

    A lower-priority rail (ProgressiveToolRail, priority 90) registers
    AFTER SkillUseRail (priority 95, descending order) — a one-shot cached
    resolve would either miss it at init or pin a stale instance after a
    hot reload. The live lookup always serves the host's CURRENT rails.
    """
    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    am = AbilityManager(owner_id="test-agent")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    local = _LocalTool("my_local_tool")
    am.add_ability(local.card, local)
    # A host with a configured_rails() (the live-lookup source).
    host = _DisclosureHost(am)
    rail.init(_fake_agent(am))
    rail._disclosure_host = host
    _skip_mcp_registration(rail)

    skill_dir = _write_skill_with_include_tools(tmp_path, "alpha", "my_local_tool")
    skill = await rail._load_skill(skill_dir, 0.0)
    rail.skills = [skill]

    # The protocol rail registers LATE (after our init): the host's rails
    # list serves it to the next live lookup.
    proto = _FakeDisclosureRail()
    _MOUNTED_PROTOS.append(proto)
    host.rails = [rail, proto]

    assert rail.disclosure_rail is proto

    # The activation reaches the protocol through the live lookup.
    session = _SessionState("s1")
    await rail.after_tool_call(_tool_call_ctx({"skill_name": "alpha"}, session))
    assert proto.pre_activated == [("alpha", ["my_local_tool"])]
    assert _disclosed(session) == {"my_local_tool"}




@pytest.mark.level1
def test_skill_rail_priority_orders_before_catalog_rail():
    """The claimed (agent-level) cards are flagged in ``before_invoke`` AFTER
    the skill scan but BEFORE the catalog rail snapshots the session's
    initial deferred directory. That ordering is guaranteed by rail priority:
    SkillUseRail (95) outranks ProgressiveToolRail (90), and hooks run in
    descending priority order."""
    from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
    from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail

    assert SkillUseRail.priority > ProgressiveToolRail.priority, (
        "SkillUseRail must outrank ProgressiveToolRail so its before_invoke "
        "flags the governed cards before the catalog snapshot"
    )












# ---------------------------------------------------------------------------
# Path-contract tests (the demo-caught regressions): these drive the REAL
# init / before_invoke / after_tool_call execution paths with NO manual state
# seeding — the earlier per-result tests stubbed the very setup steps these
# lock (the init AM assignment, the before_invoke materialization order and
# the activation agent threading), which is exactly why three regressions
# shipped green.
# ---------------------------------------------------------------------------


@pytest.mark.level1
def test_init_assigns_governance_ability_manager():
    """init must capture the agent's ability manager on its own.

    The governed-card flagging, MCP name mapping and schema lookups all go
    through ``rail._governance_ability_manager``; when init fails to assign
    it, every later step silently reads None and the schema appendix /
    pre-activation degrade (the demo-caught regression). No manual state
    seeding here — the assertion is on init's own side effect.
    """
    am = AbilityManager(owner_id="test-agent")
    rail = SkillUseRail(skills_dir="./nowhere", skill_mode="all")
    rail.init(_fake_agent(am))
    assert rail._governance_ability_manager is am




@pytest.mark.level1
@pytest.mark.asyncio
async def test_activation_reaches_real_progressive_rail(monkeypatch, tmp_path: Path):
    """The activation chain must carry the agent all the way to a REAL
    ProgressiveToolRail's pre-activation guard.

    The guard (registered DEFERRED searchable-False ToolCard) is a real
    card query — a bare un-mapped MCP name is rejected by it, which is the
    demo-caught regression (agent threading lost, names arrived bare). The
    fake protocol rail cannot catch this: it does no card lookup at all.
    """
    from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
    from openjiuwen.harness.schema.config import DeepAgentConfig

    server = McpServerConfig(
        server_id="mcp_server", server_name="mcp_server",
        server_path="http://x/mcp", client_type="streamable-http",
    )
    am = AbilityManager(owner_id="test-agent")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    am.add(server)
    underlying = {"mcp_server": ["get_power_grid_bus_info"]}

    async def fake_infos(server_id=None, **kwargs):
        return [
            SimpleNamespace(name=n, description=f"desc {n}", parameters={})
            for n in underlying.get(server_id, [])
        ]

    async def fake_list_tool_info(names=None, mcp_server_name=None):
        for n in underlying["mcp_server"]:
            model_name = f"mcp_mcp_server_{n}"
            if am.get(model_name) is None:
                am.add(McpToolCard(
                    server_name="mcp_server", server_id="mcp_server",
                    id=f"mcp_server.{n}", name=model_name,
                    description=f"desc {n}", input_params={},
                ))
        return []

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(get_mcp_tool_infos=fake_infos, add_tool=lambda *a, **k: None),
    )
    am.list_tool_info = fake_list_tool_info

    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    proto = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
    # A host with configured_rails() serving BOTH rails — the rail's live
    # lookup source.
    host = _DisclosureHost(am)
    host.rails = [rail, proto]
    rail.init(_fake_agent(am))
    rail._disclosure_host = host

    # The skill view FIRST (the claimed names derive from it)...
    _write_skill_with_include_tools(tmp_path, "alpha", "get_power_grid_bus_info")
    skill = await rail._load_skill(tmp_path / "alpha", 0.0)
    rail.skills = [skill]

    # ...then materialize (before_invoke's order).
    await am.list_tool_info()
    assert rail.disclosure_rail is proto

    # The REAL activation path: after_tool_call → disclose_on_activation →
    # proto.pre_activate_tools with the mapped prefixed name.
    session = _SessionState("s1")
    inputs = ToolCallInputs(
        tool_name="skill_tool",
        tool_args={"skill_name": "alpha"},
        tool_result=SimpleNamespace(success=True, data={"content": "SKILL body"}),
        tool_msg=SimpleNamespace(content="SKILL body"),
    )
    await rail.after_tool_call(
        AgentCallbackContext(agent=host, inputs=inputs, session=session)
    )

    # The pre-activation landed on the REAL protocol rail's ledger: the
    # prefixed name passed the card-query guard.
    preactivated = set(proto._get_preactivated_names(session))
    assert preactivated == {"mcp_mcp_server_get_power_grid_bus_info"}
    assert "mcp_mcp_server_get_power_grid_bus_info" in (
        set(proto._get_discovered_tools(session)) | preactivated
    )
    # The appendix rode the activation message with the prefixed name.
    assert "### mcp_mcp_server_get_power_grid_bus_info" in str(inputs.tool_msg.content)


@pytest.mark.level1
@pytest.mark.asyncio
async def test_real_protocol_revocation_end_to_end(monkeypatch, tmp_path: Path):
    """P0 regression on the REAL protocol: activate → revoke → the grant is
    GONE (the pre-activated authorization actually drops)."""
    from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
    from openjiuwen.harness.schema.config import DeepAgentConfig

    server = McpServerConfig(
        server_id="mcp_server", server_name="mcp_server",
        server_path="http://x/mcp", client_type="streamable-http",
    )
    am = AbilityManager(owner_id="t")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    am.add(server)
    underlying = {"mcp_server": ["get_power_grid_bus_info"]}

    async def fake_infos(server_id=None, **kwargs):
        return [
            SimpleNamespace(name=n, description=f"desc {n}", parameters={})
            for n in underlying.get(server_id, [])
        ]

    async def fake_list_tool_info(names=None, mcp_server_name=None):
        for n in underlying["mcp_server"]:
            model_name = f"mcp_mcp_server_{n}"
            if am.get(model_name) is None:
                am.add(McpToolCard(
                    server_name="mcp_server", server_id="mcp_server",
                    id=f"mcp_server.{n}", name=model_name,
                    description=f"desc {n}", input_params={},
                ))
        return []

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(get_mcp_tool_infos=fake_infos, add_tool=lambda *a, **k: None),
    )
    am.list_tool_info = fake_list_tool_info

    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    proto = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
    host = _DisclosureHost(am)
    host.rails = [rail, proto]
    rail.init(_fake_agent(am))
    rail._disclosure_host = host

    _write_skill_with_include_tools(tmp_path, "alpha", "get_power_grid_bus_info")
    skill = await rail._load_skill(tmp_path / "alpha", 0.0)
    rail.skills = [skill]
    await am.list_tool_info()

    session = _SessionState("s1")
    name = "mcp_mcp_server_get_power_grid_bus_info"

    # 1. Activate: the tool is authorized (pre-activation channel).
    await rail.after_tool_call(_skill_ctx("alpha", session, host))
    assert name in set(proto._get_discovered_tools(session)) | set(
        proto._get_preactivated_names(session)
    )

    # 2. skill_complete: revoke the skill's grants.
    await rail.after_tool_call(
        _tool_call_ctx('{"skill_name": "alpha"}', session, tool_name="skill_complete")
    )

    # 3. The grant is GONE — the union authorizes nothing anymore.
    assert name not in set(proto._get_discovered_tools(session)) | set(
        proto._get_preactivated_names(session)
    )


@pytest.mark.level1
@pytest.mark.asyncio
async def test_real_protocol_revocation_spares_search_discoveries(monkeypatch, tmp_path: Path):
    """P0's other half: revoking pre-activations must NOT un-search what the
    user found through tool_search (separate storage, union authorization)."""
    from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
    from openjiuwen.harness.schema.config import DeepAgentConfig

    server = McpServerConfig(
        server_id="mcp_server", server_name="mcp_server",
        server_path="http://x/mcp", client_type="streamable-http",
    )
    am = AbilityManager(owner_id="t")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    am.add(server)
    underlying = {"mcp_server": ["search_rag"]}

    async def fake_infos(server_id=None, **kwargs):
        return [
            SimpleNamespace(name=n, description=f"desc {n}", parameters={})
            for n in underlying.get(server_id, [])
        ]

    async def fake_list_tool_info(names=None, mcp_server_name=None):
        for n in underlying["mcp_server"]:
            model_name = f"mcp_mcp_server_{n}"
            if am.get(model_name) is None:
                am.add(McpToolCard(
                    server_name="mcp_server", server_id="mcp_server",
                    id=f"mcp_server.{n}", name=model_name,
                    description=f"desc {n}", input_params={},
                ))
        return []

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(get_mcp_tool_infos=fake_infos, add_tool=lambda *a, **k: None),
    )
    am.list_tool_info = fake_list_tool_info

    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    proto = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
    host = _DisclosureHost(am)
    host.rails = [rail, proto]
    rail.init(_fake_agent(am))
    rail._disclosure_host = host

    _write_skill_with_include_tools(tmp_path, "alpha", "search_rag")
    skill = await rail._load_skill(tmp_path / "alpha", 0.0)
    rail.skills = [skill]
    await am.list_tool_info()

    session = _SessionState("s1")
    name = "mcp_mcp_server_search_rag"

    # The user's own search discovery (written the way tool_search would).
    proto._authorize_discovered_tools(session, [name])

    # A skill ALSO pre-activates the same tool, then completes.
    await rail.after_tool_call(_skill_ctx("alpha", session, host))
    await rail.after_tool_call(
        _tool_call_ctx('{"skill_name": "alpha"}', session, tool_name="skill_complete")
    )

    # The search discovery SURVIVES the revoke; the pre-activation is gone.
    assert name in proto._get_discovered_tools(session)
    assert name not in proto._get_preactivated_names(session)


@pytest.mark.level1
@pytest.mark.asyncio
async def test_skill_gated_server_cards_are_unsearchable(monkeypatch, tmp_path: Path):
    """The registration owns the hiding right: a ``skill_gated`` server's
    cards carry ``searchable: False`` from materialization; a plain
    server's do not."""
    from openjiuwen.core.runner import Runner

    gated = McpServerConfig(
        server_id="gated_srv", server_name="gated_srv",
        server_path="http://x/g", client_type="streamable-http",
        skill_gated=True,
    )
    plain = McpServerConfig(
        server_id="plain_srv", server_name="plain_srv",
        server_path="http://x/p", client_type="streamable-http",
    )
    am = AbilityManager(owner_id="t")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    am.add(gated)
    am.add(plain)
    underlying = {"gated_srv": ["g_tool"], "plain_srv": ["p_tool"]}

    async def fake_infos(server_id=None, **kwargs):
        return [
            SimpleNamespace(name=n, description=f"desc {n}", parameters={})
            for n in underlying.get(server_id, [])
        ]

    def fake_get_mcp_tool(session, server_id, *args, **kwargs):
        # get_mcp_tool(None, server_id) -> instances for the resource layer.
        return [
            SimpleNamespace(card=SimpleNamespace(
                id=f"{server_id}.{n}", name=f"mcp_{server_id}_{n}"
            ))
            for n in underlying.get(server_id, [])
        ]

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(
            get_mcp_tool_infos=fake_infos,
            get_mcp_tool=fake_get_mcp_tool,
            add_tool=lambda *a, **k: None,
        ),
    )

    # The REAL list_tool_info materializes + marks the cards.
    await am.list_tool_info()

    gated_card = am.get("mcp_gated_srv_g_tool")
    plain_card = am.get("mcp_plain_srv_p_tool")
    assert gated_card is not None and plain_card is not None
    gated_meta = (gated_card.properties or {}).get("progressive_discovery", {})
    plain_meta = (plain_card.properties or {}).get("progressive_discovery", {})
    assert gated_meta.get("searchable") is False
    assert "searchable" not in plain_meta


@pytest.mark.level1
@pytest.mark.asyncio
async def test_rail_never_flags_cards(tmp_path: Path):
    """P1.1 regression: the rail must NOT mutate card properties — the
    hiding right lives with the registration, so SKILL.md edits can never
    strand a card as permanently unsearchable."""
    from openjiuwen.core.foundation.tool import ToolExposure

    weather = _LocalTool("get_weather")
    clock = _LocalTool("get_time")
    am = AbilityManager(owner_id="t")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    am.add_ability(weather.card, weather)
    am.add_ability(clock.card, clock)

    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    rail.init(_fake_agent(am))
    _mounted_disclosure(rail)

    _write_skill_with_include_tools(tmp_path, "alpha", "get_weather")
    skill = await rail._load_skill(tmp_path / "alpha", 0.0)
    rail.skills = [skill]

    session = _SessionState("s1")
    await rail.after_tool_call(_skill_ctx("alpha", session))

    # The activation pre-activated the claimed tool...
    assert _disclosed(session) == {"get_weather"}
    # ...and NO card was flagged — searchable stays as the registration set it.
    for card in (am.get("get_weather"), am.get("get_time")):
        assert "searchable" not in (card.properties or {}).get(
            "progressive_discovery", {}
        )
        assert card.exposure == ToolExposure.DEFERRED


@pytest.mark.level1
@pytest.mark.asyncio
async def test_relay_dispatch_passes_full_chain(monkeypatch, tmp_path: Path):
    """End-to-end relay path on a REAL ProgressiveToolRail: pre-activate →
    relay dispatch (``_call_discovered_tool``) → its nested execution passes
    ``before_tool_call`` — the second gate that checks the nested flag against
    the authorization channels.

    Regression lock for the demo-caught bug: ``before_tool_call``'s nested
    check consulted ONLY the search channel (``_get_discovered_tools``) and
    rejected a pre-activation-authorized dispatch — the model hit an endless
    "not callable yet, activate the skill" loop despite a successful
    pre-activation.
    """
    from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
    from openjiuwen.harness.schema.config import DeepAgentConfig
    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall as LlmToolCall
    from openjiuwen.core.foundation.llm.schema.message import ToolMessage

    server = McpServerConfig(
        server_id="mcp_server", server_name="mcp_server",
        server_path="http://x/mcp", client_type="streamable-http",
        skill_gated=True,
    )
    am = AbilityManager(owner_id="t")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    am.add(server)
    underlying = {"mcp_server": ["get_power_grid_bus_info"]}
    executed: List[Dict[str, Any]] = []

    async def fake_infos(server_id=None, **kwargs):
        return [
            SimpleNamespace(name=n, description=f"desc {n}", parameters={})
            for n in underlying.get(server_id, [])
        ]

    async def fake_list_tool_info(names=None, mcp_server_name=None):
        for n in underlying["mcp_server"]:
            model_name = f"mcp_mcp_server_{n}"
            if am.get(model_name) is None:
                am.add(McpToolCard(
                    server_name="mcp_server", server_id="mcp_server",
                    id=f"mcp_server.{n}", name=model_name,
                    description=f"desc {n}", input_params={},
                ))
        return []

    async def fake_execute(ctx, tool_call, session, parallel_tool_calls=False, **kw):
        # Record the dispatch; return a (result, message) pair like the
        # real AbilityManager.execute.
        executed.append({"name": tool_call.name, "args": json.loads(tool_call.arguments)})
        return [
            (
                SimpleNamespace(success=True, data={"voltage": "42.68 kV"}),
                ToolMessage(content="42.68 kV", tool_call_id=tool_call.id),
            )
        ]

    am.list_tool_info = fake_list_tool_info
    am.execute = fake_execute
    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(get_mcp_tool_infos=fake_infos, add_tool=lambda *a, **k: None),
    )

    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    proto = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
    host = _DisclosureHost(am)
    host.rails = [rail, proto]
    rail.init(_fake_agent(am))
    rail._disclosure_host = host
    # The protocol rail needs its registry for card lookups + a cached
    # inventory entry (its isolated-test fallback path).
    proto._tool_search_registry = am
    proto._cached_all_tool_infos = []

    _write_skill_with_include_tools(tmp_path, "alpha", "get_power_grid_bus_info")
    skill = await rail._load_skill(tmp_path / "alpha", 0.0)
    rail.skills = [skill]
    await am.list_tool_info()

    session = _SessionState("s1")
    name = "mcp_mcp_server_get_power_grid_bus_info"

    # 1. Activate: the tool is pre-activated through the REAL protocol.
    await rail.after_tool_call(_skill_ctx("alpha", session, host))
    assert name in proto._get_preactivated_names(session)

    # 2. Relay dispatch (the tool_call wrapper's callback) — the model calls
    # tool_call; the protocol rail dispatches the authorized target through
    # the ability manager. (No search discovery exists: search channel empty.)
    assert proto._get_discovered_tools(session) == []
    wrapper_ctx = AgentCallbackContext(
        agent=host,
        inputs=ToolCallInputs(
            tool_call=LlmToolCall(
                id="call_1", type="function", name="tool_call",
                arguments=json.dumps({"name": name, "args": {"caseId": "1", "caseVer": 1, "nodeId": "1"}}),
            ),
            tool_name="tool_call",
            tool_args={"name": name, "args": {"caseId": "1", "caseVer": 1, "nodeId": "1"}},
        ),
        session=session,
    )
    output = await proto._call_discovered_tool(
        name, {"caseId": "1", "caseVer": 1, "nodeId": "1"}, session, wrapper_ctx
    )

    # 3. The dispatch executed the target — the nested execution was NOT
    # rejected by before_tool_call (the second gate's union check).
    assert output.success is True
    assert executed and executed[0]["name"] == name

    # 4. And the second gate directly: a nested-flagged call to the
    # pre-activated (but never searched) name passes before_tool_call.
    gate_ctx = AgentCallbackContext(
        agent=host,
        inputs=ToolCallInputs(
            tool_call=LlmToolCall(id="c2", type="function", name=name, arguments="{}"),
            tool_name=name,
            tool_args={},
        ),
        session=session,
    )
    from openjiuwen.harness.rails.progressive_tool_rail import _NESTED_TOOL_CALL_KEY

    gate_ctx.extra[_NESTED_TOOL_CALL_KEY] = True
    await proto.before_tool_call(gate_ctx)
    assert gate_ctx.extra.get("_skip_tool") is not True
    assert getattr(gate_ctx.inputs, "tool_result", None) is None or not (
        isinstance(gate_ctx.inputs.tool_result, dict)
        and gate_ctx.inputs.tool_result.get("success") is False
    )


@pytest.mark.level1
@pytest.mark.asyncio
async def test_search_after_preactivation_keeps_fingerprint(monkeypatch, tmp_path: Path):
    """P0 regression: an UNRELATED tool_search after a skill pre-activation
    must not erase the pre-activated tools' fingerprints.

    The fingerprint store is shared by both authorization channels; the
    search write path (``_set_discovered_tools``) used to trim the store to
    the search list alone, so the next ``tool_call`` on a pre-activated tool
    found no expected fingerprint and wrongly revoked its authorization
    ("has changed, activate the skill again"). The trim now keeps the
    union of the search list and the pre-activated names.
    """
    from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
    from openjiuwen.harness.schema.config import DeepAgentConfig

    server = McpServerConfig(
        server_id="mcp_server", server_name="mcp_server",
        server_path="http://x/mcp", client_type="streamable-http",
        skill_gated=True,
    )
    am = AbilityManager(owner_id="t")
    am.set_tool_exposure_policy(progressive_tool_enabled=True)
    am.add(server)
    underlying = {"mcp_server": ["get_weather", "search_rag"]}

    async def fake_infos(server_id=None, **kwargs):
        return [
            SimpleNamespace(name=n, description=f"desc {n}", parameters={})
            for n in underlying.get(server_id, [])
        ]

    async def fake_list_tool_info(names=None, mcp_server_name=None):
        for n in underlying["mcp_server"]:
            model_name = f"mcp_mcp_server_{n}"
            if am.get(model_name) is None:
                am.add(McpToolCard(
                    server_name="mcp_server", server_id="mcp_server",
                    id=f"mcp_server.{n}", name=model_name,
                    description=f"desc {n}", input_params={},
                ))
        return []

    monkeypatch.setattr(
        Runner,
        "resource_mgr",
        SimpleNamespace(get_mcp_tool_infos=fake_infos, add_tool=lambda *a, **k: None),
    )
    am.list_tool_info = fake_list_tool_info

    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all")
    proto = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
    host = _DisclosureHost(am)
    host.rails = [rail, proto]
    rail.init(_fake_agent(am))
    rail._disclosure_host = host
    proto._tool_search_registry = am

    _write_skill_with_include_tools(tmp_path, "alpha", "get_weather")
    skill = await rail._load_skill(tmp_path / "alpha", 0.0)
    rail.skills = [skill]
    await am.list_tool_info()

    session = _SessionState("s1")
    gated = "mcp_mcp_server_get_weather"
    unrelated = "mcp_mcp_server_search_rag"

    # 1. Activate: get_weather is pre-activated with its fingerprint.
    await rail.after_tool_call(_skill_ctx("alpha", session, host))
    assert gated in proto._get_preactivated_names(session)
    fingerprints_after_activation = proto._get_discovered_tool_fingerprints(session) or {}
    assert gated in fingerprints_after_activation

    # 2. The model runs an UNRELATED tool_search (only search_rag matches).
    proto._authorize_discovered_tools(session, [unrelated])

    # 3. The pre-activated tool's fingerprint SURVIVED the search write.
    fingerprints_after_search = proto._get_discovered_tool_fingerprints(session) or {}
    assert gated in fingerprints_after_search, (
        "an unrelated tool_search erased a pre-activated tool's fingerprint"
    )
    # And both channels remain authorized.
    assert gated in proto._get_preactivated_names(session)
    assert unrelated in proto._get_discovered_tools(session)

    # 4. A drift drop on ONE tool must not erase the OTHER's fingerprint
    # (the old list-based re-trim also cascaded).
    proto._drop_stale_authorization(session, unrelated)
    fingerprints_after_drop = proto._get_discovered_tool_fingerprints(session) or {}
    assert gated in fingerprints_after_drop
    assert unrelated not in fingerprints_after_drop
    # The per-source ledger no longer carries the dropped name either.
    for names in proto._get_preactivated_map(session).values():
        assert unrelated not in names
