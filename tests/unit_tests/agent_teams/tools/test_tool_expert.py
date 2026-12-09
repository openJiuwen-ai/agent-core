# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Leader expert tools: view_experts / view_expert_groups / spawn_expert (SDD-0032)."""

from __future__ import annotations

import builtins
import json
import pathlib
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.agent.agent_configurator import AgentConfigurator
from openjiuwen.agent_teams.agent.scheduling.scheduler import TeamScheduler
from openjiuwen.agent_teams.agent.spawn_manager import _template_fields
from openjiuwen.agent_teams.agent.team_agent import TeamAgent
from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.experts import (
    PackageLocation,
    apply_template_snapshot,
    bound_agent_group,
    compose_template_member,
    load_agent_group_package,
    template_snapshot,
)
from openjiuwen.agent_teams.fork import ForkContext
from openjiuwen.agent_teams.external import external_cli_agent_spec_from_template, merge_external_cli_config
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.rails.team_context import ExpertBinding
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.status import MemberStatus
from openjiuwen.agent_teams.schema.team import (
    ExternalCliAgentSpec,
    ExternalCliBuiltinModel,
    ExternalCliMemberSpec,
    TeamMemberSpec,
    TeamRole,
    TeamRuntimeContext,
)
from openjiuwen.agent_teams.spawn.external_cli_spawn import _external_cli_config_for_member
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.agent_teams.tools.locales import make_translator
from openjiuwen.agent_teams.tools.member_options import get_member_agent_template, get_member_options
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.agent_teams.tools.tool_expert import _rank_by_query
from openjiuwen.agent_teams.tools.tool_factory import create_team_tools
from openjiuwen.agent_teams.tools.tool_member import SpawnTeammateTool
from openjiuwen.agent_teams.tools.tool_permissions import EXPERT_TOOLS
from openjiuwen.core.foundation.llm.schema.message import SystemMessage, UserMessage
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec, WorkspaceSpec

_TEAM = "expert_team"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _expert_package(root: Path, name: str, **fields: Any) -> Path:
    persona = root / "persona" / "identity.md"
    persona.parent.mkdir(parents=True, exist_ok=True)
    persona.write_text(f"You are {name}, working in {{{{ workspace }}}}.\n", encoding="utf-8")
    skill = root / "skills" / f"{name}-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text("---\nname: s\n---\n", encoding="utf-8")
    payload: dict[str, Any] = {
        "package_type": "agent_template",
        "name": name,
        "description": f"{name} description",
        "display_name": {"zh": f"{name} 专家", "en": f"{name} expert"},
        "category": "Testing",
        "version": "1.0.0",
        "persona": {"dir": "persona"},
        "skills": [{"dir": f"skills/{name}-skill"}],
    }
    payload.update(fields)
    _write_json(root / "manifest.json", payload)
    return root


def _group_package(root: Path) -> Path:
    _write_json(
        root / "manifest.json",
        {
            "package_type": "agent_group",
            "name": root.name,
            "display_name": {"zh": "设计团", "en": "Designers"},
            "description": "A design group",
            "instruction": "Collaborate on shots.",
            "tags": [{"id": "video"}],
            "agents": ["leader", "clip", "cli-member"],
        },
    )
    _expert_package(root / "agents" / "leader", "leader", persona={"dir": "."})
    (root / "agents" / "leader" / "AGENT.md").write_text("# leader rules\n", encoding="utf-8")
    _expert_package(root / "agents" / "clip", "clip", display_name={"zh": "视频镜头师", "en": "Shot Artist"})
    _expert_package(
        root / "agents" / "cli-member",
        "cli-member",
        runtime={"provider_name": "claudecode", "config": {"claude_turn_idle_timeout_s": 30}},
    )
    return root


class FakeCatalog:
    """In-memory ExpertCatalog over test package directories."""

    def __init__(self, experts: dict[str, Path], groups: dict[str, Path]):
        self.experts = experts
        self.groups = groups
        self.calls = 0

    async def list_expert_packages(self) -> list[PackageLocation]:
        self.calls += 1
        return [PackageLocation(name, path, "local") for name, path in self.experts.items()]

    async def locate_expert(self, name: str) -> PackageLocation:
        self.calls += 1
        if name not in self.experts:
            raise ValueError(f"expert {name!r} is not installed")
        return PackageLocation(name, self.experts[name], "builtin")

    async def list_group_packages(self) -> list[PackageLocation]:
        self.calls += 1
        return [PackageLocation(name, path, "builtin") for name, path in self.groups.items()]

    async def locate_group(self, name: str) -> PackageLocation:
        self.calls += 1
        if name not in self.groups:
            raise ValueError(f"group {name!r} is not installed")
        return PackageLocation(name, self.groups[name], "builtin")


@pytest.fixture
def sdk_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep registration tests independent of optional external CLI SDKs."""
    from openjiuwen.agent_teams.external.cli_agent import backends

    monkeypatch.setattr(backends, "missing_sdk_requirement", lambda name: None)


@pytest.fixture
def packages(tmp_path: Path) -> dict[str, Path]:
    broken = tmp_path / "experts" / "broken"
    broken.mkdir(parents=True)
    (broken / "manifest.json").write_text("{not json", encoding="utf-8")
    return {
        "finance": _expert_package(tmp_path / "experts" / "finance", "finance"),
        "claude-expert": _expert_package(
            tmp_path / "experts" / "claude-expert",
            "claude-expert",
            runtime={"provider_name": "claudecode", "config": {"skill_conflict": "replace"}},
        ),
        "dsh-expert": _expert_package(
            tmp_path / "experts" / "dsh-expert", "dsh-expert", runtime={"provider_name": "dsh"}
        ),
        "broken": broken,
        "designer": _group_package(tmp_path / "groups" / "designer"),
    }


@pytest.fixture
def catalog(packages: dict[str, Path]) -> FakeCatalog:
    experts = {name: packages[name] for name in ("finance", "claude-expert", "dsh-expert", "broken")}
    return FakeCatalog(experts, {"designer": packages["designer"]})


@pytest_asyncio.fixture
async def db() -> AsyncIterator[TeamDatabase]:
    token = set_session_id("expert-session")
    database = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    try:
        await database.initialize()
        await database.team.create_team(team_name=_TEAM, display_name="Experts", leader_member_name="leader1")
        yield database
    finally:
        reset_session_id(token)
        await database.close()


@pytest.fixture
def inline_members_on(monkeypatch):
    """Turn on the inline-member hard switch for tests that exercise the feature itself."""
    from openjiuwen.agent_teams import constants

    monkeypatch.setattr(constants, "INLINE_TASK_MEMBER_ENABLED", True)


def _backend(
    db: TeamDatabase,
    *external: ExternalCliAgentSpec,
    enable_fork: bool = False,
    dispatch_mode: str = "autonomous",
    leader_forkable: bool = True,
) -> TeamBackend:
    return TeamBackend(
        team_name=_TEAM,
        member_name="leader1",
        is_leader=True,
        db=db,
        messager=AsyncMock(spec=Messager),
        external_cli_agents=list(external),
        enable_fork=enable_fork,
        leader_forkable=leader_forkable,
        dispatch_mode=dispatch_mode,
    )


def _tools(
    backend: TeamBackend,
    catalog: FakeCatalog | None,
    *,
    binding: ExpertBinding | None = None,
    lang: str = "cn",
    dispatch_mode: str = "autonomous",
) -> dict[str, Any]:
    tools = create_team_tools(
        role="leader",
        agent_team=backend,
        lang=lang,
        dispatch_mode=dispatch_mode,
        expert_catalog=catalog,
        expert_binding=binding or ExpertBinding(persona_workspace="/ws/teammate"),
    )
    return {tool.card.name: tool for tool in tools}


async def _member_count(db: TeamDatabase) -> int:
    return len(await db.member.get_team_members(_TEAM))


def _teammate_base() -> DeepAgentSpec:
    return DeepAgentSpec(language="cn", skills=["base-skill"], workspace=WorkspaceSpec(root_path="/ws/teammate"))


# ---------------------------------------------------------------------------
# 1. Gating
# ---------------------------------------------------------------------------


@pytest.mark.level0
@pytest.mark.parametrize("role", ["leader", "teammate"])
@pytest.mark.parametrize("dispatch_mode", ["autonomous", "scheduled"])
def test_expert_tools_only_exist_for_a_leader_with_a_catalog(
    db: TeamDatabase, catalog: FakeCatalog, role: str, dispatch_mode: str
) -> None:
    backend = _backend(db)
    without = {
        tool.card.name
        for tool in create_team_tools(role=role, agent_team=backend, dispatch_mode=dispatch_mode, lang="en")
    }
    with_catalog = {
        tool.card.name
        for tool in create_team_tools(
            role=role, agent_team=backend, dispatch_mode=dispatch_mode, lang="en", expert_catalog=catalog
        )
    }
    assert not without & EXPERT_TOOLS
    expected_extra = set(EXPERT_TOOLS) if role == "leader" else set()
    assert with_catalog - without == expected_extra
    assert without <= with_catalog


# ---------------------------------------------------------------------------
# 2-3. Views
# ---------------------------------------------------------------------------


@pytest.mark.level0
@pytest.mark.asyncio
async def test_view_experts_lists_without_arguments_and_skips_broken_packages(
    db: TeamDatabase, catalog: FakeCatalog
) -> None:
    tools = _tools(_backend(db), catalog)
    with (
        patch("openjiuwen.agent_teams.tools.tool_expert.aload_agent_template_package") as full_loader,
        patch("openjiuwen.agent_teams.tools.tool_expert.aload_agent_group_package") as group_loader,
    ):
        listed = await tools["view_experts"].invoke({})
        got = await tools["view_experts"].invoke({"action": "get", "name": "finance"})
        filtered = await tools["view_experts"].invoke({"query": "CLAUDE"})
    full_loader.assert_not_called()
    group_loader.assert_not_called()

    assert [item["name"] for item in listed.data["experts"]] == ["finance", "claude-expert", "dsh-expert"]
    text = tools["view_experts"].render_for_llm(listed)
    assert "display_name=finance 专家" in text and "runtime=claudecode" in text
    assert [item["name"] for item in filtered.data["experts"]] == ["claude-expert"]
    detail = got.data["expert"]
    assert (detail["version"], detail["source"], detail["skills"]) == ("1.0.0", "builtin", ["finance-skill"])


@pytest.mark.level1
@pytest.mark.asyncio
async def test_view_experts_get_needs_an_installed_name(db: TeamDatabase, catalog: FakeCatalog) -> None:
    tool = _tools(_backend(db), catalog)["view_experts"]
    missing = await tool.invoke({"action": "get"})
    assert missing.error == "'name' is required for action 'get'"
    unknown = await tool.invoke({"action": "get", "name": "nobody"})
    assert "not installed" in unknown.error and "finance" in unknown.error
    broken = await tool.invoke({"action": "get", "name": "broken"})
    assert "cannot be read" in broken.error


@pytest.mark.level0
@pytest.mark.asyncio
async def test_view_expert_groups_list_and_get(db: TeamDatabase, catalog: FakeCatalog) -> None:
    tool = _tools(_backend(db), catalog)["view_expert_groups"]
    with patch("openjiuwen.agent_teams.tools.tool_expert.aload_agent_group_package") as group_loader:
        listed = await tool.invoke({})
        by_capability = await tool.invoke({"capabilities": ["video", "audio"]})
        got = await tool.invoke({"action": "get", "name": "designer"})
    group_loader.assert_not_called()

    assert listed.data["groups"][0]["members"] == 2, "leader is not counted as spawnable"
    assert by_capability.data["groups"] == []
    members = {item["name"]: item for item in got.data["group"]["members"]}
    assert list(members) == ["leader", "clip", "cli-member"]
    assert members["leader"]["spawnable"] is False
    assert members["clip"]["display_name"] == "视频镜头师"
    assert (members["cli-member"]["runtime"], members["cli-member"]["spawnable"]) == ("claudecode", False), (
        "no claude CLI is declared for this team"
    )


@pytest.mark.level1
@pytest.mark.asyncio
async def test_view_expert_groups_expands_one_member(db: TeamDatabase, catalog: FakeCatalog) -> None:
    tool = _tools(_backend(db), catalog, lang="en")["view_expert_groups"]
    one = await tool.invoke({"action": "get", "name": "designer", "member": "clip"})
    assert one.data["member"]["display_name"] == "Shot Artist"
    assert one.data["member"]["group"] == "designer"
    assert "spawnable: true" in tool.render_for_llm(one)
    unknown = await tool.invoke({"action": "get", "name": "designer", "member": "ghost"})
    assert unknown.error == "Member 'ghost' is not in expert group 'designer' (members: leader, clip, cli-member)"


@pytest.mark.level0
@pytest.mark.asyncio
async def test_view_experts_list_query_ranks_by_relevance(db: TeamDatabase, tmp_path: Path) -> None:
    root = tmp_path / "ranked"
    experts = {
        "weather": _expert_package(root / "weather", "weather", display_name={"zh": "天气助手"}),
        "notes": _expert_package(
            root / "notes", "notes", display_name={"zh": "笔记助手"}, description="偶尔整理理财记录"
        ),
        "finance": _expert_package(
            root / "finance", "finance", display_name={"zh": "个人理财专家"}, tags=[{"zh": "理财"}]
        ),
    }
    tool = _tools(_backend(db), FakeCatalog(experts, {}))["view_experts"]

    by_words = await tool.invoke({"query": "理财专家"})
    by_name = await tool.invoke({"query": "Notes"})
    by_prefix = await tool.invoke({"query": "fin"})

    assert [item["name"] for item in by_words.data["experts"]] == ["finance", "notes"], (
        "display name and tags outweigh a description mention; the unrelated expert is dropped"
    )
    assert [item["name"] for item in by_name.data["experts"]][0] == "notes"
    assert [item["name"] for item in by_prefix.data["experts"]] == ["finance"], "prefix queries still match"


@pytest.mark.level1
@pytest.mark.asyncio
async def test_view_expert_groups_list_query_searches_member_texts(db: TeamDatabase, catalog: FakeCatalog) -> None:
    tool = _tools(_backend(db), catalog)["view_expert_groups"]

    by_member = await tool.invoke({"query": "镜头"})
    filtered_out = await tool.invoke({"query": "镜头", "capabilities": ["audio"]})
    unrelated = await tool.invoke({"query": "weather"})

    assert [item["name"] for item in by_member.data["groups"]] == ["designer"]
    assert filtered_out.data["groups"] == []
    assert unrelated.data["groups"] == []


@pytest.mark.level0
@pytest.mark.asyncio
async def test_view_experts_scopes_to_the_bound_group_under_scheduled_dispatch(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    binding = ExpertBinding(bound_group=bound_agent_group(_bound_spec(packages)))
    tool = _tools(_backend(db), catalog, binding=binding, dispatch_mode="scheduled")["view_experts"]

    listed = await tool.invoke({})
    searched = await tool.invoke({"query": "镜头"})
    member = await tool.invoke({"action": "get", "name": "clip"})
    outside = await tool.invoke({"action": "get", "name": "finance"})
    standalone = await tool.invoke({"group": "*"})

    assert (listed.data["group"], listed.data["bound"]) == ("designer", True)
    assert [item["name"] for item in listed.data["experts"]] == ["clip", "cli-member"], "leader is never listed"
    assert all(item["predefined"] for item in listed.data["experts"])
    text = tool.render_for_llm(listed)
    assert "spawn_expert(expert=<name>, group='designer')" in text
    assert "name=cli-member" in text and "spawnable=false" in text, "no claude CLI is declared for this team"
    assert [item["name"] for item in searched.data["experts"]] == ["clip"]
    assert (member.data["member"]["group"], member.data["member"]["display_name"]) == ("designer", "视频镜头师")
    assert "is not in expert group 'designer'" in outside.error and "group='*'" in outside.error
    assert [item["name"] for item in standalone.data["experts"]] == ["finance", "claude-expert", "dsh-expert"]
    assert "默认范围" in tool.card.description


@pytest.mark.level1
@pytest.mark.asyncio
async def test_view_experts_keeps_the_single_experts_by_default_outside_scheduled_dispatch(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    binding = ExpertBinding(bound_group=bound_agent_group(_bound_spec(packages)))
    tool = _tools(_backend(db), catalog, binding=binding)["view_experts"]

    listed = await tool.invoke({})

    assert listed.data["group"] is None
    assert [item["name"] for item in listed.data["experts"]] == ["finance", "claude-expert", "dsh-expert"]
    assert "默认范围" not in tool.card.description
    assert "{{" not in tool.card.description


@pytest.mark.level1
@pytest.mark.asyncio
async def test_view_experts_group_argument_browses_any_installed_group(db: TeamDatabase, catalog: FakeCatalog) -> None:
    tool = _tools(_backend(db), catalog, lang="en")["view_experts"]

    listed = await tool.invoke({"group": "designer"})
    member = await tool.invoke({"action": "get", "group": "designer", "name": "clip"})
    missing = await tool.invoke({"group": "nobody"})
    unknown_member = await tool.invoke({"action": "get", "group": "designer", "name": "ghost"})

    assert (listed.data["group"], listed.data["bound"]) == ("designer", False)
    assert not any(item["predefined"] for item in listed.data["experts"])
    assert member.data["member"]["display_name"] == "Shot Artist"
    assert "spawnable: true" in tool.render_for_llm(member)
    assert missing.error == "Expert group 'nobody' is not installed (installed: designer)"
    assert unknown_member.error == "Member 'ghost' is not in expert group 'designer' (members: leader, clip, cli-member)"


@pytest.mark.level1
def test_rank_by_query_pins_exact_names_then_scores_then_substring_hits() -> None:
    names = ["finance-pro", "finance", "refinance"]
    documents = [
        "finance-pro finance finance finance finance",
        "finance 理财",
        "refinance",
    ]

    assert _rank_by_query("finance", names, documents) == [1, 0, 2], (
        "exact name first although finance-pro scores higher; refinance matches only as a substring"
    )
    assert _rank_by_query(None, names, documents) == [0, 1, 2]
    assert _rank_by_query("weather", names, documents) == []


@pytest.mark.level1
def test_rank_by_query_keeps_catalog_order_on_ties() -> None:
    assert _rank_by_query("分析", ["b", "a"], ["数据分析", "数据分析"]) == [0, 1]


# ---------------------------------------------------------------------------
# 4-5. spawn_expert — member rows and rejections
# ---------------------------------------------------------------------------


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.parametrize(("dispatch_mode", "source"), [("scheduled", "researcher"), ("autonomous", None)])
async def test_spawn_expert_injects_registration_snapshot_on_first_start(
    db: TeamDatabase, catalog: FakeCatalog, dispatch_mode: str, source: str | None
) -> None:
    backend = _backend(db, enable_fork=True, dispatch_mode=dispatch_mode)
    leader = TeamAgent(AgentCard())
    leader._configurator = MagicMock(member_name="leader1", team_backend=backend)
    source_agent = leader if source is None else MagicMock()
    messages = [SystemMessage(content="source persona"), UserMessage(content="prior findings")]
    native = source_agent.resources.harness.get_deep_agent.return_value
    native.get_current_context.return_value = messages
    native.capture_completed_turn_fork.return_value = ForkContext.from_agent(native)
    native.get_current_context.reset_mock()
    spawn_manager = MagicMock(spawned_handles={}, lookup_inprocess_agent=MagicMock(return_value=source_agent))
    spawn_manager.build_context_from_db = AsyncMock(
        return_value=TeamRuntimeContext(role=TeamRole.TEAMMATE, member_name="finance-1")
    )
    spawn_manager.spawn_teammate = AsyncMock(side_effect=[RuntimeError("startup failed"), None])
    leader._spawn_manager = spawn_manager
    backend.set_expert_fork_capture(leader._capture_expert_fork)
    tools = _tools(backend, catalog, dispatch_mode=dispatch_mode)
    tool = tools["spawn_expert"]
    assert {"fork", "fork_source"} <= tool.card.input_params["properties"].keys()
    assert "fork_source" in tool.card.description

    inputs = {"expert": "finance", "member_name": "finance-1", "fork": True}
    if source is not None:
        inputs["fork_source"] = source
    result = await tool.invoke(inputs)
    assert result.success, result.error
    row = await backend.get_member("finance-1")
    assert row.status == MemberStatus.UNSTARTED.value
    assert get_member_agent_template(row).ref == {"name": "finance", "group": None}
    messages.append(UserMessage(content="after registration"))
    assert not (await tool.invoke(inputs)).success
    duplicate = await tools["spawn_teammate"].invoke(
        {"member_name": "finance-1", "display_name": "Finance", "desc": "Duplicate", "fork": True}
    )
    assert not duplicate.success

    with pytest.raises(RuntimeError, match="startup failed"):
        await backend.startup_member("finance-1", leader._on_teammate_created)
    if dispatch_mode == "scheduled":
        task = await tools["create_task"].invoke(
            {"tasks": [{"title": "Review findings", "content": "Check the evidence", "assignee": "finance-1"}]}
        )
        assert task.success, task.error
        scheduler = TeamScheduler(
            leader,
            blueprint=SimpleNamespace(spec=TeamAgentSpec(team_name=_TEAM, agents={"leader": DeepAgentSpec()})),
            infra=SimpleNamespace(
                task_manager=backend.task_manager,
                message_manager=backend.message_manager,
                team_backend=backend,
            ),
        )
        await scheduler.activate()
    else:
        assert await backend.startup_member("finance-1", leader._on_teammate_created)
    assert spawn_manager.spawn_teammate.await_count == 2
    assert backend.pending_fork_on_spawn("finance-1") is None
    ctx = spawn_manager.spawn_teammate.call_args.args[0]
    snapshot = spawn_manager.spawn_teammate.call_args.kwargs["fork_from"]
    assert ctx.fork_source == (source or "leader1")
    assert snapshot.to_messages() == [UserMessage(content="prior findings")]
    if source is not None:
        spawn_manager.lookup_inprocess_agent.assert_called_with(source)
        native.capture_completed_turn_fork.assert_called()
        native.get_current_context.assert_not_called()
    else:
        native.get_current_context.assert_called()
        native.capture_completed_turn_fork.assert_not_called()


@pytest.mark.level0
@pytest.mark.asyncio
async def test_spawn_expert_busy_source_does_not_register_member(db: TeamDatabase, catalog: FakeCatalog) -> None:
    backend = _backend(db, enable_fork=True)
    backend.set_expert_fork_capture(MagicMock(side_effect=ValueError("member must be idle")))
    result = await _tools(backend, catalog)["spawn_expert"].invoke(
        {"expert": "finance", "member_name": "finance-1", "fork": True, "fork_source": "researcher"}
    )
    assert not result.success
    assert "member must be idle" in result.error
    assert await _member_count(db) == 0


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["cn", "en"])
async def test_spawn_expert_rejects_fork_when_capture_is_unavailable(
    db: TeamDatabase, catalog: FakeCatalog, lang: str
) -> None:
    backend = _backend(db, enable_fork=True)
    tool = _tools(backend, catalog, lang=lang)["spawn_expert"]
    assert {"fork", "fork_source"}.isdisjoint(tool.card.input_params["properties"])
    assert "fork_source" not in tool.card.description
    result = await tool.invoke({"expert": "finance", "member_name": "finance-1", "fork": True})
    assert not result.success
    assert "in-process" in result.error
    assert await _member_count(db) == 0


@pytest.mark.level0
@pytest.mark.asyncio
async def test_spawn_expert_rejects_fork_into_external_expert(db: TeamDatabase, catalog: FakeCatalog) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"), enable_fork=True)
    capture = MagicMock()
    backend.set_expert_fork_capture(capture)
    tool = _tools(backend, catalog)["spawn_expert"]
    result = await tool.invoke({"expert": "claude-expert", "member_name": "cli-1", "fork": True})
    assert not result.success
    assert "native expert" in result.error
    capture.assert_not_called()
    assert await _member_count(db) == 0


@pytest.mark.level0
@pytest.mark.asyncio
async def test_spawn_single_expert_writes_persona_desc_and_snapshot(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    backend = _backend(db)
    tool = _tools(backend, catalog)["spawn_expert"]
    result = await tool.invoke(
        {"expert": "finance", "member_name": "finance-1", "desc": "Covers funds", "prompt": "Answer briefly."}
    )
    assert result.success, result.error
    assert tool.render_for_llm(result).startswith("Expert member registered: member_name=finance-1")

    row = await backend.get_member("finance-1")
    assert row.role == TeamRole.TEAMMATE.value
    assert row.display_name == "finance 专家"
    assert row.desc == "finance description\n\nCovers funds"
    assert row.prompt == "You are finance, working in /ws/teammate.\n\nAnswer briefly."
    record = get_member_agent_template(row)
    assert record.ref == {"name": "finance", "group": None}
    assert record.version == "1.0.0"
    assert record.snapshot["prompt_sections"] == []
    assert Path(record.snapshot["skills"][0]["dir"]).name == "finance-skill"
    assert record.external_cli is None


@pytest.mark.level0
@pytest.mark.asyncio
async def test_spawn_group_member_and_template_desc_when_desc_omitted(
    db: TeamDatabase, catalog: FakeCatalog
) -> None:
    backend = _backend(db)
    tool = _tools(backend, catalog)["spawn_expert"]
    result = await tool.invoke({"expert": "clip", "group": "designer", "member_name": "clip-1"})
    assert result.success, result.error
    row = await backend.get_member("clip-1")
    assert row.desc == "clip description"
    assert row.display_name == "视频镜头师"
    assert "Collaborate on shots." in row.prompt, "the group instruction is part of the persona"
    assert get_member_agent_template(row).ref == {"name": "clip", "group": "designer"}


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inputs", "error"),
    [
        ({"expert": "leader", "group": "designer", "member_name": "x-1"}, "cannot be spawned as a teammate"),
        ({"expert": "nobody", "member_name": "x-1"}, "Expert 'nobody' is not installed"),
        ({"expert": "clip", "group": "nowhere", "member_name": "x-1"}, "Expert group 'nowhere' is not installed"),
        ({"expert": "ghost", "group": "designer", "member_name": "x-1"}, "members: clip, cli-member"),
        ({"expert": "broken", "member_name": "x-1"}, "Expert 'broken' cannot be loaded"),
        ({"expert": "finance", "member_name": "Bad_Name"}, "Invalid member_name"),
        ({"expert": "dsh-expert", "member_name": "x-1"}, "unsupported runtime"),
        ({"expert": "finance", "member_name": "x-1", "external_cli": {"fallback_model_name": "m"}}, "omit it"),
        ({"expert": "claude-expert", "member_name": "x-1"}, "is not declared"),
    ],
)
async def test_spawn_expert_rejections_write_no_member_row(
    db: TeamDatabase, catalog: FakeCatalog, inputs: dict[str, Any], error: str
) -> None:
    backend = _backend(db)
    result = await _tools(backend, catalog)["spawn_expert"].invoke(inputs)
    assert not result.success
    assert error in result.error
    assert await _member_count(db) == 0


@pytest.mark.level1
@pytest.mark.asyncio
async def test_spawn_expert_rejects_a_taken_member_name(db: TeamDatabase, catalog: FakeCatalog) -> None:
    tool = _tools(_backend(db), catalog)["spawn_expert"]
    assert (await tool.invoke({"expert": "finance", "member_name": "finance-1"})).success
    second = await tool.invoke({"expert": "finance", "member_name": "finance-1"})
    assert "already exists" in second.error
    assert await _member_count(db) == 1


@pytest.mark.level1
@pytest.mark.asyncio
async def test_spawn_expert_rejects_a_cli_whose_sdk_is_missing(db: TeamDatabase, catalog: FakeCatalog) -> None:
    from openjiuwen.agent_teams.external.cli_agent.backends import SdkRequirement

    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    missing = SdkRequirement(module="claude_agent_sdk", distribution="claude-agent-sdk", extra="claude")
    with patch("openjiuwen.agent_teams.external.cli_agent.backends.missing_sdk_requirement", return_value=missing):
        result = await _tools(backend, catalog)["spawn_expert"].invoke(
            {"expert": "claude-expert", "member_name": "cli-1"}
        )
    assert "is not installed in this environment" in result.error
    assert await _member_count(db) == 0


# ---------------------------------------------------------------------------
# 6-8, 12. Build from the row: spec selection, cold recovery, cross-path
# ---------------------------------------------------------------------------


@pytest.mark.level0
@pytest.mark.asyncio
async def test_spawned_member_is_built_from_its_row_snapshot_even_after_the_package_changes(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    backend = _backend(db)
    tool = _tools(backend, catalog)["spawn_expert"]
    assert (await tool.invoke({"expert": "clip", "group": "designer", "member_name": "clip-1"})).success
    template_at_spawn = get_member_agent_template(await backend.get_member("clip-1"))

    # Upgrade, then uninstall the package: the row alone rebuilds the member.
    _expert_package(packages["designer"] / "agents" / "clip", "clip", description="changed")
    shutil.rmtree(packages["designer"])
    snapshot, external, ref = _template_fields(await backend.get_member("clip-1"))
    assert snapshot == template_at_spawn.snapshot
    assert ref == template_at_spawn.ref
    assert external is None

    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec(), "teammate": _teammate_base()})
    built = AgentConfigurator.resolve_agent_spec(spec, TeamRole.TEAMMATE, "clip-1", agent_template_spec=snapshot)
    assert built.agent_template_spec == snapshot
    assert built.skills == ["base-skill", "clip-skill"]
    plain = AgentConfigurator.resolve_agent_spec(spec, TeamRole.TEAMMATE, "other")
    assert plain is spec.agents["teammate"], "members without a snapshot keep the shared base"


@pytest.mark.level0
@pytest.mark.asyncio
async def test_predefined_and_spawned_members_assemble_identically(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    template = load_agent_group_package(packages["designer"])["clip"]
    predefined = compose_template_member(_teammate_base(), template)

    backend = _backend(db)
    tool = _tools(backend, catalog)["spawn_expert"]
    assert (await tool.invoke({"expert": "clip", "group": "designer", "member_name": "clip-1"})).success
    row = await backend.get_member("clip-1")
    snapshot, _, _ = _template_fields(row)
    spawned_spec = apply_template_snapshot(_teammate_base(), snapshot)

    assert spawned_spec.agent_template_spec == predefined.spec.agent_template_spec
    assert spawned_spec.skills == predefined.spec.skills
    assert row.prompt == predefined.persona

    # A predefined member's own spec still wins over any snapshot.
    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec(), "teammate": _teammate_base(), "clip": predefined.spec})
    chosen = AgentConfigurator.resolve_agent_spec(spec, TeamRole.TEAMMATE, "clip", agent_template_spec={"x": 1})
    assert chosen is spec.agents["clip"]


# ---------------------------------------------------------------------------
# 16. No blocking file IO on the tool path
# ---------------------------------------------------------------------------


def _refuse_on_thread(owner: Any, name: str, loop_thread: int) -> Any:
    """Patch ``owner.name`` so it fails on the event-loop thread and works on worker threads."""
    original = getattr(owner, name)

    def _guarded(*args: Any, **kwargs: Any) -> Any:
        if threading.get_ident() == loop_thread:
            raise AssertionError("blocking file IO on an expert tool path")
        return original(*args, **kwargs)

    return patch.object(owner, name, _guarded)


@pytest.mark.level0
@pytest.mark.asyncio
async def test_expert_tools_do_no_blocking_file_io(db: TeamDatabase, catalog: FakeCatalog) -> None:
    tools = _tools(_backend(db), catalog)
    loop_thread = threading.get_ident()
    blocking = [
        _refuse_on_thread(builtins, "open", loop_thread),
        *(
            _refuse_on_thread(pathlib.Path, name, loop_thread)
            for name in ("read_text", "read_bytes", "open", "is_file", "is_dir", "exists", "resolve", "iterdir", "rglob")
        ),
    ]
    for patcher in blocking:
        patcher.start()
    try:
        results = [
            await tools["view_experts"].invoke({}),
            await tools["view_experts"].invoke({"action": "get", "name": "finance"}),
            await tools["view_expert_groups"].invoke({}),
            await tools["view_expert_groups"].invoke({"action": "get", "name": "designer", "member": "clip"}),
            await tools["spawn_expert"].invoke({"expert": "finance", "member_name": "finance-1"}),
            await tools["spawn_expert"].invoke({"expert": "clip", "group": "designer", "member_name": "clip-1"}),
        ]
    finally:
        for patcher in blocking:
            patcher.stop()
    assert all(result.success for result in results), [result.error for result in results]


# ---------------------------------------------------------------------------
# 17. Bound AgentGroup: more instances of a predefined member
# ---------------------------------------------------------------------------


def _bound_spec(packages: dict[str, Path], *external: ExternalCliAgentSpec) -> TeamAgentSpec:
    templates = load_agent_group_package(packages["designer"])
    clip = compose_template_member(_teammate_base(), templates["clip"])
    return TeamAgentSpec(
        agents={"leader": DeepAgentSpec(), "teammate": _teammate_base(), "clip": clip.spec},
        agent_group_name="designer",
        predefined_members=[
            TeamMemberSpec(member_name="clip", display_name="视频镜头师", desc="clip description", prompt=clip.persona),
            ExternalCliMemberSpec(
                member_name="cli-member",
                display_name="CLI member",
                desc="cli description",
                prompt="cli persona",
                external_cli=external_cli_agent_spec_from_template(templates["cli-member"]),
            ),
        ],
        external_cli_agents=list(external),
    )


@pytest.mark.level0
@pytest.mark.asyncio
async def test_bound_group_member_spawns_from_the_team_spec_not_the_disk(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    spec = _bound_spec(packages)
    backend = _backend(db)
    tools = _tools(backend, catalog, binding=ExpertBinding(bound_group=bound_agent_group(spec)))
    # The predefined clip already occupies the display name.
    await backend.spawn_member("clip", "视频镜头师", AgentCard(name="clip"))
    shutil.rmtree(packages["designer"])
    catalog.calls = 0

    result = await tools["spawn_expert"].invoke(
        {"expert": "clip", "group": "designer", "member_name": "clip-2", "desc": "负责第 11–20 镜"}
    )
    assert result.success, result.error
    assert catalog.calls == 0, "a bound group member never goes through the catalog"
    row = await backend.get_member("clip-2")
    assert row.display_name == "视频镜头师（clip-2）"
    assert row.prompt == spec.predefined_members[0].prompt
    assert row.desc == "clip description\n\n负责第 11–20 镜"
    assert get_member_agent_template(row).snapshot == spec.agents["clip"].agent_template_spec


@pytest.mark.level0
@pytest.mark.asyncio
async def test_bound_group_left_out_of_the_spec_spawns_members_on_demand(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec(), "teammate": _teammate_base()}, agent_group_name="designer")
    backend = _backend(db)
    binding = ExpertBinding(bound_group=bound_agent_group(spec), persona_workspace="/ws/teammate")
    tools = _tools(backend, catalog, binding=binding, dispatch_mode="scheduled")

    listed = await tools["view_experts"].invoke({})
    spawned = await tools["spawn_expert"].invoke({"expert": "clip", "group": "designer", "member_name": "clip"})

    assert [item["name"] for item in listed.data["experts"]] == ["clip", "cli-member"]
    assert not any(item["predefined"] for item in listed.data["experts"]), "an empty roster has no predefined member"
    assert spawned.success, spawned.error
    assert catalog.calls > 0, "a bound member missing from the spec is loaded through the catalog"
    row = await backend.get_member("clip")
    assert row.display_name == "视频镜头师"
    template = load_agent_group_package(packages["designer"])["clip"]
    assert get_member_agent_template(row).snapshot == template_snapshot(template)


@pytest.mark.level1
@pytest.mark.asyncio
async def test_bound_group_rejects_non_members_and_the_leader(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    spec = _bound_spec(packages)
    tool = _tools(_backend(db), catalog, binding=ExpertBinding(bound_group=bound_agent_group(spec)))["spawn_expert"]
    not_member = await tool.invoke({"expert": "brief", "group": "designer", "member_name": "brief-1"})
    assert not_member.error == "'brief' is not a member of expert group 'designer' (members: clip, cli-member)"
    leader = await tool.invoke({"expert": "leader", "group": "designer", "member_name": "leader-2"})
    assert "cannot be spawned as a teammate" in leader.error


# ---------------------------------------------------------------------------
# 18. External runtime experts
# ---------------------------------------------------------------------------


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_installed")
async def test_external_expert_registers_an_external_cli_member_with_the_merged_config(
    db: TeamDatabase, catalog: FakeCatalog
) -> None:
    declared = ExternalCliAgentSpec(cli_agent="claude", env={"HOST_ONLY": "1"}, skills=[{"dir": "/host/skill"}])
    backend = _backend(db, declared)
    tool = _tools(backend, catalog)["spawn_expert"]
    result = await tool.invoke({"expert": "claude-expert", "member_name": "cli-1"})
    assert result.success, result.error
    assert "cli_agent=claude" in tool.render_for_llm(result)

    row = await backend.get_member("cli-1")
    options = get_member_options(row)
    assert row.role == TeamRole.EXTERNAL_CLI.value
    assert options.cli_agent == "claude"
    assert options.agent_template.snapshot is None
    merged = ExternalCliAgentSpec.model_validate(options.agent_template.external_cli)
    assert merged.env == {"HOST_ONLY": "1"}, "declared host fields are kept"
    assert merged.skill_conflict == "replace"
    assert [Path(skill["dir"]).name for skill in merged.skills] == ["skill", "claude-expert-skill"]

    # Cold recovery / process spawn: the config is read back from the row.
    _, template_external, _ = _template_fields(row)
    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec()}, external_cli_agents=[declared])
    assert _external_cli_config_for_member(spec, "cli-1", "claude", template_external) == merged
    assert _external_cli_config_for_member(spec, "cli-1", "claude") == declared


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "models",
    [
        {"model_name": "*"},
        {"model_name": "gpt"},
        {"fallback_model_name": 3},
        {"fallback_model_name": "pool-model"},
        {"builtin_model": "sonnet"},
        {"effort": "high"},
    ],
)
async def test_external_expert_model_rules_match_spawn_teammate_cli_agent(
    db: TeamDatabase, catalog: FakeCatalog, models: dict[str, Any]
) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    external_cli = {key: value for key, value in models.items() if key != "model_name"}
    expert = await _tools(backend, catalog, lang="en")["spawn_expert"].invoke(
        {"expert": "claude-expert", "member_name": "cli-1", "model_name": models.get("model_name"),
         "external_cli": external_cli}
    )
    direct = await SpawnTeammateTool(backend, make_translator("en")).invoke(
        {"member_name": "cli-2", "display_name": "d", "desc": "p", "cli_agent": "claude",
         "model_name": models.get("model_name"), "external_cli": external_cli}
    )
    assert not expert.success and not direct.success
    assert expert.error.replace("spawn_expert", "TOOL") == direct.error.replace("spawn_teammate", "TOOL")
    assert await _member_count(db) == 0


@pytest.mark.level1
def test_external_cli_schema_offers_builtin_models_only_when_declared(db: TeamDatabase, catalog: FakeCatalog) -> None:
    plain = _tools(_backend(db, ExternalCliAgentSpec(cli_agent="claude")), catalog)["spawn_expert"]
    assert set(plain.card.input_params["properties"]["external_cli"]["properties"]) == {"fallback_model_name"}
    with_catalog = _tools(
        _backend(db, ExternalCliAgentSpec(cli_agent="claude", builtin_models=[ExternalCliBuiltinModel(name="sonnet")])),
        catalog,
    )["spawn_expert"]
    properties = with_catalog.card.input_params["properties"]["external_cli"]["properties"]
    assert set(properties) == {"fallback_model_name", "builtin_model", "effort"}
    assert "<builtin_model_catalog>" in properties["builtin_model"]["description"]


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_installed")
async def test_bound_external_member_spawns_more_instances_with_the_predefined_config(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    declared = ExternalCliAgentSpec(cli_agent="claude", env={"HOST": "1"})
    spec = _bound_spec(packages, declared)
    backend = _backend(db, declared)
    tool = _tools(backend, catalog, binding=ExpertBinding(bound_group=bound_agent_group(spec)))["spawn_expert"]
    result = await tool.invoke({"expert": "cli-member", "group": "designer", "member_name": "cli-member-2"})
    assert result.success, result.error
    row = await backend.get_member("cli-member-2")
    stored = ExternalCliAgentSpec.model_validate(get_member_agent_template(row).external_cli)
    assert stored == merge_external_cli_config(declared, spec.predefined_members[1].external_cli)
    assert stored.claude_turn_idle_timeout_s == 30
    assert row.prompt == "cli persona"


@pytest.mark.level1
def test_merge_rejects_mismatched_cli_kinds() -> None:
    with pytest.raises(ValueError, match="declared config is for 'codex'"):
        merge_external_cli_config(ExternalCliAgentSpec(cli_agent="codex"), ExternalCliAgentSpec(cli_agent="claude"))


# ---------------------------------------------------------------------------
# Injection: host setter → leader assembly → TeamToolRail
# ---------------------------------------------------------------------------


def _leader_tool_names(spec: TeamAgentSpec) -> set[str]:
    import asyncio

    native = spec.build().harness.inner_agent
    asyncio.run(native.ensure_initialized())
    return set(native.ability_manager._tools.keys())


@pytest.mark.level0
def test_host_catalog_reaches_the_leader_tool_rail(catalog: FakeCatalog) -> None:
    from openjiuwen.agent_teams.runtime import TeamRuntimeManager
    from openjiuwen.agent_teams.schema.blueprint import TransportSpec

    def _spec(team_name: str) -> TeamAgentSpec:
        return TeamAgentSpec(
            agents={"leader": DeepAgentSpec()},
            team_name=team_name,
            transport=TransportSpec(type="pyzmq", params={"team_id": team_name, "node_id": "team_leader"}),
        )

    assert TeamRuntimeManager.expert_catalog() is None
    assert not _leader_tool_names(_spec("no-catalog")) & EXPERT_TOOLS
    TeamRuntimeManager.set_expert_catalog(catalog)
    try:
        assert TeamRuntimeManager.expert_catalog() is catalog
        assert EXPERT_TOOLS <= _leader_tool_names(_spec("with-catalog"))
    finally:
        TeamRuntimeManager.set_expert_catalog(None)


@pytest.mark.level1
def test_expert_binding_reads_the_bound_group_and_persona_workspace(packages: dict[str, Path]) -> None:
    from openjiuwen.agent_teams.agent.agent_configurator import _derive_expert_binding

    binding = _derive_expert_binding(_bound_spec(packages))
    assert binding.persona_workspace == "/ws/teammate"
    assert binding.bound_group.name == "designer"
    assert binding.bound_group.member_names() == ["clip", "cli-member"]
    assert _derive_expert_binding(TeamAgentSpec(agents={"leader": DeepAgentSpec()})).bound_group is None


@pytest.mark.level1
def test_template_fields_survive_the_process_spawn_payload() -> None:
    """Process spawn ships the runtime context as JSON; no catalog is needed on the other side."""
    from openjiuwen.agent_teams.schema.team import TeamRuntimeContext

    ctx = TeamRuntimeContext(
        agent_template_spec={"agent_card": {"name": "clip"}, "skills": []},
        template_external_cli=ExternalCliAgentSpec(cli_agent="claude", env={"HOST": "1"}),
    )
    restored = TeamRuntimeContext.model_validate(ctx.model_dump(mode="json"))
    assert restored.agent_template_spec == ctx.agent_template_spec
    assert restored.template_external_cli == ctx.template_external_cli


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


@pytest.mark.level1
@pytest.mark.asyncio
async def test_spawned_persona_uses_the_base_spec_language_like_predefined_members(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    """The leader speaks en, the teammate base has no language: both paths render with "cn"."""
    base = DeepAgentSpec(language=None, workspace=WorkspaceSpec(root_path="/ws/teammate"))
    predefined = compose_template_member(base, load_agent_group_package(packages["designer"])["clip"])
    backend = _backend(db)
    tool = _tools(
        backend,
        catalog,
        binding=ExpertBinding(persona_workspace="/ws/teammate", persona_language=base.language),
        lang="en",
    )["spawn_expert"]
    assert (await tool.invoke({"expert": "clip", "group": "designer", "member_name": "clip-1"})).success
    assert (await backend.get_member("clip-1")).prompt == predefined.persona


@pytest.mark.level1
@pytest.mark.asyncio
async def test_spawn_expert_turns_unexpected_errors_into_a_failed_output(
    db: TeamDatabase, catalog: FakeCatalog
) -> None:
    async def _broken(name: str) -> PackageLocation:
        raise OSError("disk unavailable")

    catalog.locate_expert = _broken
    result = await _tools(_backend(db), catalog)["spawn_expert"].invoke({"expert": "finance", "member_name": "f-1"})
    assert not result.success
    assert result.error == "Internal error: disk unavailable"
    assert await _member_count(db) == 0


@pytest.mark.level1
@pytest.mark.asyncio
async def test_external_group_member_is_spawnable_only_when_its_cli_is_declared(
    db: TeamDatabase, catalog: FakeCatalog
) -> None:
    async def _cli_member_spawnable(backend: TeamBackend) -> bool:
        got = await _tools(backend, catalog)["view_expert_groups"].invoke({"action": "get", "name": "designer"})
        return {item["name"]: item for item in got.data["group"]["members"]}["cli-member"]["spawnable"]

    assert await _cli_member_spawnable(_backend(db)) is False
    assert await _cli_member_spawnable(_backend(db, ExternalCliAgentSpec(cli_agent="claude"))) is True


@pytest.mark.level1
@pytest.mark.asyncio
async def test_snapshot_of_a_deleted_package_fails_loudly_when_mounted(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    """SDD-0032 §7 #7: a member whose package directory was removed cannot silently lose its tools."""
    from openjiuwen.harness.resources import resolve_agent_template_parts
    from openjiuwen.harness.schema.build_context import BuildContext
    from openjiuwen.harness.schema.extension_spec import AgentTemplateSpec

    tool_file = packages["finance"] / "tools" / "lookup.py"
    tool_file.parent.mkdir(parents=True)
    tool_file.write_text("class Lookup:\n    pass\n", encoding="utf-8")
    manifest = json.loads((packages["finance"] / "manifest.json").read_text(encoding="utf-8"))
    manifest["tools"] = [{"file": "tools/lookup.py", "class": "Lookup"}]
    (packages["finance"] / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    backend = _backend(db)
    assert (await _tools(backend, catalog)["spawn_expert"].invoke({"expert": "finance", "member_name": "f-1"})).success
    snapshot, _, _ = _template_fields(await backend.get_member("f-1"))
    shutil.rmtree(packages["finance"])
    with pytest.raises(Exception, match="lookup.py"):
        resolve_agent_template_parts(AgentTemplateSpec.model_validate(snapshot), BuildContext(language="cn"))


# ---------------------------------------------------------------------------
# Scheduled create_task: inline members declared from an expert template
# ---------------------------------------------------------------------------


def _scheduled_create_task(backend: TeamBackend, catalog: FakeCatalog | None, **binding: Any) -> Any:
    tools = create_team_tools(
        role="leader",
        agent_team=backend,
        dispatch_mode="scheduled",
        lang="cn",
        expert_catalog=catalog,
        expert_binding=ExpertBinding(persona_workspace="/ws/teammate", **binding),
    )
    return {tool.card.name: tool for tool in tools}["create_task"]


def _expert_task(task_id: str, member_name: str, **member: Any) -> dict:
    return {
        "task_id": task_id,
        "title": task_id,
        "content": "shoot it",
        "member": {"member_name": member_name, "lifetime": "shutdown", **member},
    }


@pytest.mark.level0
@pytest.mark.usefixtures("inline_members_on")
def test_inline_member_offers_expert_fields_only_with_a_catalog(db: TeamDatabase, catalog: FakeCatalog) -> None:
    def _member_schema(tool: Any) -> dict:
        return tool.card.input_params["properties"]["tasks"]["items"]["properties"]["member"]

    plain = _member_schema(_scheduled_create_task(_backend(db), None))
    assert "expert" not in plain["properties"]
    assert set(plain["required"]) == {"member_name", "display_name", "desc", "lifetime"}
    with_catalog = _member_schema(_scheduled_create_task(_backend(db), catalog))
    assert {"expert", "group"} <= set(with_catalog["properties"])
    assert set(with_catalog["required"]) == {"member_name", "lifetime"}


@pytest.mark.level0
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.asyncio
async def test_inline_member_runs_as_an_expert_like_spawn_expert(
    db: TeamDatabase, catalog: FakeCatalog, packages: dict[str, Path]
) -> None:
    backend = _backend(db)
    tool = _scheduled_create_task(backend, catalog)
    result = await tool.invoke(
        {
            "tasks": [
                _expert_task("t1", "clip-1", expert="clip", group="designer", desc="负责第 1–10 镜"),
                _expert_task("t2", "clip-2", expert="clip", group="designer"),
            ]
        }
    )
    assert result.success, result.error
    assert "expert=designer/clip" in tool.render_for_llm(result)

    first, second = await backend.get_member("clip-1"), await backend.get_member("clip-2")
    template = load_agent_group_package(packages["designer"])["clip"]
    assert first.prompt == compose_template_member(_teammate_base(), template).persona
    assert first.desc == "clip description\n\n负责第 1–10 镜"
    assert (first.display_name, second.display_name) == ("视频镜头师", "视频镜头师（clip-2）")
    record = get_member_agent_template(first)
    assert record.ref == {"name": "clip", "group": "designer"}
    assert record.snapshot["prompt_sections"] == []
    assert get_member_options(first).lifetime == "shutdown"


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("member", "error"),
    [
        ({"expert": "finance", "external_cli": {"fallback_model_name": "m"}}, "runs natively"),
        ({"expert": "claude-expert", "cli_agent": "claude"}, "member.cli_agent and member.expert are exclusive"),
        ({"expert": "nobody"}, "member.expert: Expert 'nobody' is not installed"),
        ({"expert": "leader", "group": "designer"}, "cannot be spawned as a teammate"),
        ({"group": "designer"}, "member.group needs member.expert"),
    ],
)
@pytest.mark.usefixtures("inline_members_on")
async def test_inline_expert_rejections_write_nothing(
    db: TeamDatabase, catalog: FakeCatalog, member: dict, error: str
) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    result = await _scheduled_create_task(backend, catalog).invoke({"tasks": [_expert_task("t1", "x-1", **member)]})
    assert not result.success
    assert error in result.error
    assert await _member_count(db) == 0


@pytest.mark.level1
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.asyncio
async def test_inline_expert_without_a_catalog_is_rejected(db: TeamDatabase) -> None:
    result = await _scheduled_create_task(_backend(db), None).invoke(
        {"tasks": [_expert_task("t1", "clip-1", expert="clip", group="designer", display_name="d", desc="d")]}
    )
    assert "provides no expert catalog" in result.error
    assert await _member_count(db) == 0


# ---------------------------------------------------------------------------
# Scheduled create_task: inline members on an external CLI
# ---------------------------------------------------------------------------


def _cli_task(task_id: str, member_name: str, **member: Any) -> dict:
    return _expert_task(
        task_id,
        member_name,
        **{"cli_agent": "claude", "display_name": "Reviewer", "desc": "reviews", "prompt": "review it", **member},
    )


@pytest.mark.level0
@pytest.mark.usefixtures("inline_members_on")
def test_inline_member_offers_cli_fields_only_when_cli_kinds_are_declared(
    db: TeamDatabase, catalog: FakeCatalog
) -> None:
    def _member_props(backend: TeamBackend) -> dict:
        tool = _scheduled_create_task(backend, catalog)
        return tool.card.input_params["properties"]["tasks"]["items"]["properties"]["member"]["properties"]

    assert not {"cli_agent", "external_cli"} & set(_member_props(_backend(db)))
    plain = _member_props(_backend(db, ExternalCliAgentSpec(cli_agent="claude")))
    assert set(plain["external_cli"]["properties"]) == {"fallback_model_name"}
    with_catalog = _member_props(
        _backend(db, ExternalCliAgentSpec(cli_agent="claude", builtin_models=[ExternalCliBuiltinModel(name="sonnet")]))
    )
    assert set(with_catalog["external_cli"]["properties"]) == {"fallback_model_name", "builtin_model", "effort"}
    assert "<builtin_model_catalog>" in with_catalog["external_cli"]["properties"]["builtin_model"]["description"]


@pytest.mark.level0
@pytest.mark.usefixtures("inline_members_on")
def test_cli_agent_enum_lists_the_declared_kinds(db: TeamDatabase, catalog: FakeCatalog) -> None:
    """The cli_agent enum is the declared kind set — the leader sees the legal values."""
    kinds = [ExternalCliAgentSpec(cli_agent="claude"), ExternalCliAgentSpec(cli_agent="acme.my_agent")]
    backend = _backend(db, *kinds)
    teammate = SpawnTeammateTool(backend, make_translator("en")).card.input_params["properties"]
    assert teammate["cli_agent"]["enum"] == ["acme.my_agent", "claude"]

    tool = _scheduled_create_task(backend, catalog)
    member = tool.card.input_params["properties"]["tasks"]["items"]["properties"]["member"]["properties"]
    assert member["cli_agent"]["enum"] == ["acme.my_agent", "claude"]


@pytest.mark.level0
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.parametrize("builtin_models", [[], [ExternalCliBuiltinModel(name="sonnet")]])
def test_spawn_teammate_cli_fields_match_the_inline_member(
    db: TeamDatabase, catalog: FakeCatalog, builtin_models: list[ExternalCliBuiltinModel]
) -> None:
    """spawn_teammate and scheduled create_task's inline member declare an external CLI member alike."""
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude", builtin_models=builtin_models))
    tool = _scheduled_create_task(backend, catalog)
    member = tool.card.input_params["properties"]["tasks"]["items"]["properties"]["member"]["properties"]
    teammate = SpawnTeammateTool(backend, make_translator("cn")).card.input_params["properties"]
    for field in ("cli_agent", "external_cli"):
        assert teammate[field]["type"] == member[field]["type"]
    assert set(teammate["external_cli"]["properties"]) == set(member["external_cli"]["properties"])


@pytest.mark.level0
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_installed")
async def test_inline_external_expert_registers_like_spawn_expert(db: TeamDatabase, catalog: FakeCatalog) -> None:
    declared = ExternalCliAgentSpec(cli_agent="claude", env={"HOST_ONLY": "1"}, skills=[{"dir": "/host/skill"}])
    backend = _backend(db, declared)
    spawned = await _tools(backend, catalog)["spawn_expert"].invoke({"expert": "claude-expert", "member_name": "cli-1"})
    assert spawned.success, spawned.error
    tool = _scheduled_create_task(backend, catalog)
    result = await tool.invoke({"tasks": [_expert_task("t1", "cli-2", expert="claude-expert", lifetime="dormant")]})
    assert result.success, result.error
    assert "lifetime=dormant, expert=claude-expert, cli_agent=claude]" in tool.render_for_llm(result)

    reference, inline = await backend.get_member("cli-1"), await backend.get_member("cli-2")
    assert inline.role == TeamRole.EXTERNAL_CLI.value
    assert backend.get_external_cli_agent("cli-2") == "claude"
    assert get_member_options(inline).lifetime == "dormant"
    assert inline.prompt == reference.prompt
    assert get_member_agent_template(inline) == get_member_agent_template(reference)
    # Retirement reads the row only: the scheduler's scan and the member's own settle.
    await db.member.update_member_status("cli-2", _TEAM, "ready")
    assert ("cli-2", "ready", "dormant") in await backend.list_retirable_members()
    assert await backend.get_member_lifetime("cli-2") == "dormant"


@pytest.mark.level0
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_installed")
async def test_inline_cli_agent_member_registers_like_spawn_teammate(db: TeamDatabase, catalog: FakeCatalog) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    tool = _scheduled_create_task(backend, catalog)
    result = await tool.invoke({"tasks": [_cli_task("t1", "rev-1")]})
    assert result.success, result.error
    assert "lifetime=shutdown, cli_agent=claude]" in tool.render_for_llm(result)

    row = await backend.get_member("rev-1")
    options = get_member_options(row)
    assert (row.role, row.display_name, row.desc, row.prompt) == (
        TeamRole.EXTERNAL_CLI.value,
        "Reviewer",
        "reviews",
        "review it",
    )
    assert (options.cli_agent, options.lifetime, options.agent_template) == ("claude", "shutdown", None)
    assert (await backend.task_manager.get("t1")).assignee == "rev-1"


@pytest.mark.level1
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_installed")
async def test_cli_members_need_no_private_prompt(db: TeamDatabase, catalog: FakeCatalog) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    inline = await _scheduled_create_task(backend, catalog).invoke({"tasks": [_cli_task("t1", "rev-1", prompt="")]})
    assert inline.success, inline.error
    tool = SpawnTeammateTool(backend, make_translator("en"))
    assert "prompt" not in tool.card.input_params["required"]
    direct = await tool.invoke({"member_name": "rev-2", "display_name": "d", "desc": "d", "cli_agent": "claude"})
    assert direct.success, direct.error
    assert [(await backend.get_member(name)).prompt for name in ("rev-1", "rev-2")] == ["", ""]


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "models",
    [
        {"model_name": "*"},
        {"fallback_model_name": 3},
        {"fallback_model_name": "pool-model"},
        {"builtin_model": "sonnet"},
        {"effort": "high"},
    ],
)
@pytest.mark.usefixtures("inline_members_on")
async def test_inline_cli_member_model_rules_match_spawn_teammate(
    db: TeamDatabase, catalog: FakeCatalog, models: dict[str, Any]
) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    external_cli = {key: value for key, value in models.items() if key != "model_name"}
    member = {"external_cli": external_cli, **({"model_name": models["model_name"]} if "model_name" in models else {})}
    inline = await _scheduled_create_task(backend, catalog).invoke({"tasks": [_cli_task("t1", "rev-1", **member)]})
    direct = await SpawnTeammateTool(backend, make_translator("en")).invoke(
        {"member_name": "rev-2", "display_name": "d", "desc": "p", "cli_agent": "claude", **member}
    )
    assert not inline.success and not direct.success
    assert inline.error.endswith(direct.error.replace("spawn_teammate", "create_task"))
    assert await _member_count(db) == 0


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("member", "error"),
    [
        ({"cli_agent": "codex"}, "cli_agent 'codex' is not declared"),
        ({"cli_agent": None, "external_cli": {"fallback_model_name": "m"}}, "applies only to an external CLI member"),
        ({"external_cli": "claude"}, "member.external_cli must be an object"),
        ({"isolation": "worktree"}, "member.isolation cannot be set for an external CLI member"),
    ],
)
@pytest.mark.usefixtures("inline_members_on")
async def test_inline_cli_member_rejections_write_nothing(
    db: TeamDatabase, catalog: FakeCatalog, member: dict, error: str
) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    result = await _scheduled_create_task(backend, catalog).invoke({"tasks": [_cli_task("t1", "rev-1", **member)]})
    assert not result.success
    assert error in result.error
    assert await _member_count(db) == 0


@pytest.mark.level1
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.asyncio
async def test_inline_external_expert_rejects_isolation_like_spawn_expert(
    db: TeamDatabase, catalog: FakeCatalog
) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    task = _expert_task("t1", "cli-2", expert="claude-expert", isolation="worktree")
    result = await _scheduled_create_task(backend, catalog).invoke({"tasks": [task]})
    assert not result.success
    assert "member.isolation cannot be set for expert" in result.error
    assert "external CLI runtime" in result.error
    assert await _member_count(db) == 0


@pytest.mark.level1
@pytest.mark.usefixtures("inline_members_on")
@pytest.mark.asyncio
async def test_inline_cli_member_needs_declared_cli_kinds(db: TeamDatabase, catalog: FakeCatalog) -> None:
    result = await _scheduled_create_task(_backend(db), catalog).invoke({"tasks": [_cli_task("t1", "rev-1")]})
    assert "declares no external CLI kinds" in result.error
    assert await _member_count(db) == 0


@pytest.mark.level1
@pytest.mark.asyncio
async def test_rejected_batch_rolls_back_external_cli_members(db: TeamDatabase, catalog: FakeCatalog) -> None:
    backend = _backend(db, ExternalCliAgentSpec(cli_agent="claude"))
    result = await _scheduled_create_task(backend, catalog).invoke(
        {
            "tasks": [
                _cli_task("t1", "rev-1"),
                _expert_task("t2", "cli-2", expert="claude-expert"),
                _cli_task("t3", "rev-3", external_cli={"fallback_model_name": "pool-model"}),
            ]
        }
    )
    assert not result.success
    assert await _member_count(db) == 0
    assert backend.external_cli_agent_names() == frozenset()


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, "leader1"])
async def test_cli_leader_rejects_forking_from_itself(
    db: TeamDatabase, catalog: FakeCatalog, source: str | None
) -> None:
    backend = _backend(db, enable_fork=True, leader_forkable=False)
    capture = MagicMock()
    backend.set_expert_fork_capture(capture)
    tools = _tools(backend, catalog)
    expert_inputs = {"expert": "finance", "member_name": "finance-1", "fork": True}
    teammate_inputs = {"member_name": "dev-1", "display_name": "Dev", "desc": "Developer", "fork": True}
    if source is not None:
        expert_inputs["fork_source"] = source
        teammate_inputs["fork_source"] = source
    for name, inputs in (("spawn_expert", expert_inputs), ("spawn_teammate", teammate_inputs)):
        result = await tools[name].invoke(inputs)
        assert not result.success
        assert "native in-process teammate" in result.error
    capture.assert_not_called()
    assert await _member_count(db) == 0


@pytest.mark.level0
@pytest.mark.asyncio
async def test_cli_leader_forks_a_teammate_from_a_native_source(db: TeamDatabase, catalog: FakeCatalog) -> None:
    backend = _backend(db, enable_fork=True, leader_forkable=False)
    tool = _tools(backend, catalog)["spawn_teammate"]
    result = await tool.invoke(
        {"member_name": "dev-1", "display_name": "Dev", "desc": "Developer", "fork": True, "fork_source": "reader"}
    )
    assert result.success
    assert backend.pending_fork_on_spawn("dev-1")["source"] == "reader"


@pytest.mark.level0
@pytest.mark.parametrize("lang", ["cn", "en"])
@pytest.mark.parametrize("leader_forkable", [True, False])
def test_fork_prose_follows_whether_the_leader_can_be_a_source(
    db: TeamDatabase, catalog: FakeCatalog, lang: str, leader_forkable: bool
) -> None:
    backend = _backend(db, enable_fork=True, leader_forkable=leader_forkable)
    backend.set_expert_fork_capture(MagicMock())
    tools = _tools(backend, catalog, lang=lang)
    marker = "harness"
    for name in ("spawn_teammate", "spawn_expert"):
        card = tools[name].card
        fork_source = card.input_params["properties"]["fork_source"]["description"]
        assert (marker in card.description) is not leader_forkable
        assert (marker in fork_source) is not leader_forkable
        assert "{{" not in card.description
