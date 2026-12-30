# coding: utf-8

"""Tests for TeamPolicyRail: static sections plus team-state delivery."""

from __future__ import annotations

import pytest

from unittest.mock import AsyncMock

from openjiuwen.agent_teams.prompts import (
    TeamSectionName,
    build_team_extra_section,
    build_team_identity_section,
    build_team_lifecycle_section,
    build_team_member_system_prompt,
    build_team_role_section,
    build_team_static_sections,
    build_team_workflow_section,
)
from openjiuwen.agent_teams.inbound_render import render_event
from openjiuwen.agent_teams.rails import TeamPolicyRail
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.team_context import TEAM_CONTEXT_STATE_KEY
from openjiuwen.core.foundation.llm import AssistantMessage, ToolMessage, UserMessage
from openjiuwen.core.single_agent.rail.base import UserMessageInputs
from openjiuwen.core.single_agent.prompts.builder import SystemPromptBuilder
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY,
    PromptAttachmentManager,
)
from tests.test_logger import logger

# Session id the team-context tests bind their context to.
_SESSION_ID = "s1"


class _StubSession:
    """Session stand-in exposing the id + the per-member state bucket.

    The delivery baseline lives in this bucket in production, keyed by the
    member's ``agent_id``; here a plain dict is enough to prove the rail writes
    it and reads it back on a rebuild.
    """

    def __init__(self, session_id: str = _SESSION_ID) -> None:
        self._session_id = session_id
        self.state: dict = {}
        self.commits = 0

    def get_session_id(self) -> str:
        """Return the bound session id."""
        return self._session_id

    def get_state(self, key: str | None = None):
        """Read one key out of the session state."""
        if key is None:
            return dict(self.state)
        return self.state.get(key)

    def update_state(self, data: dict) -> None:
        """Shallow-merge into the session state."""
        self.state.update(data)

    async def commit(self) -> None:
        """Record that the state was flushed."""
        self.commits += 1


class _StubModelContext:
    """ModelContext stand-in holding a plain message list."""

    def __init__(self, messages: list | None = None) -> None:
        self.messages = list(messages or [])

    def get_messages(self, size: int | None = None, with_history: bool = True) -> list:
        """Return the live message list (same objects, as the real one does)."""
        return list(self.messages)

    async def add_messages(self, message) -> list:
        """Append one message or a list of them to the tail."""
        if isinstance(message, list):
            self.messages.extend(message)
        else:
            self.messages.append(message)
        return self.messages


class _StubContext:
    """Minimal AgentCallbackContext stand-in with a session + model context."""

    def __init__(
            self,
            session: _StubSession | None = None,
            messages: list | None = None,
    ) -> None:
        self.session = session if session is not None else _StubSession()
        self.context = _StubModelContext(messages)
        self.inputs = None
        self.extra: dict = {}


async def _admit(
        rail: TeamPolicyRail,
        ctx: _StubContext,
        *parts: str,
        source: str = "query",
        prefix: str = "",
):
    """Admit one batch of inputs the way ``ReActAgent._admit_user_message`` does.

    Rails see the queued inputs as a mutable list before they are joined, so
    they may drop or prepend entries; only what survives becomes the message
    that joins the conversation.
    """
    batch = list(parts)
    ctx.inputs = UserMessageInputs(parts=batch, source=source)
    await rail.on_user_message(ctx)
    ctx.inputs = None
    body = "\n".join(batch)
    message = UserMessage(content=f"{prefix}{body}")
    ctx.context.messages.append(message)
    return message


def _team_texts(ctx: _StubContext) -> str:
    """Join every message body so tests can assert on delivered team state."""
    return "\n".join(str(message.content) for message in ctx.context.messages)


# ---------------------------------------------------------------------------
# Section builders
# ---------------------------------------------------------------------------


class TestTeamRoleSection:
    @pytest.mark.level0
    def test_leader_role_section(self):
        section = build_team_role_section(
            role=TeamRole.LEADER,
            language="cn",
        )
        assert section is not None
        assert section.name == TeamSectionName.ROLE
        assert section.priority == 11

        content = section.render("cn")
        assert "# 团队角色" in content
        assert "create_task" in content  # from leader_policy.md

    @pytest.mark.level0
    def test_teammate_role_section(self):
        section = build_team_role_section(
            role=TeamRole.TEAMMATE,
            language="cn",
        )
        content = section.render("cn")
        assert "view_task" in content  # from teammate_policy.md

    @pytest.mark.level0
    def test_role_section_carries_no_member_name(self):
        # The member's own name is the only per-member value; it lives in the
        # identity content, so the role section stays byte-identical for every
        # member sharing a role (shared prompt-prefix cache).
        section = build_team_role_section(role=TeamRole.TEAMMATE, language="cn")
        content = section.render("cn")
        assert "你的 member_name" not in content


class TestTeamIdentitySection:
    @pytest.mark.level0
    def test_identity_section(self):
        section = build_team_identity_section(member_name="dev1", language="cn")
        assert section is not None
        assert section.name == TeamSectionName.IDENTITY
        assert section.priority == 10
        content = section.render("cn")
        assert "# 成员身份" in content
        assert "你的 member_name: dev1" in content

    @pytest.mark.level0
    def test_identity_section_without_any_member_content(self):
        assert build_team_identity_section(member_name=None, language="cn") is None


class TestTeamWorkflowSection:
    @pytest.mark.level0
    def test_leader_workflow(self):
        section = build_team_workflow_section(
            role=TeamRole.LEADER,
            team_mode="default",
            language="cn",
        )
        assert section is not None
        assert section.name == TeamSectionName.WORKFLOW
        assert section.priority == 13
        content = section.render("cn")
        assert "# 工作流程" in content
        assert "build_team" in content

    @pytest.mark.level0
    def test_leader_workflow_predefined(self):
        section = build_team_workflow_section(
            role=TeamRole.LEADER,
            team_mode="predefined",
            language="cn",
        )
        assert section is not None
        content = section.render("cn")
        assert "预定义团队模式" in content

    @pytest.mark.level0
    def test_leader_workflow_hybrid(self):
        section = build_team_workflow_section(
            role=TeamRole.LEADER,
            team_mode="hybrid",
            language="cn",
        )
        assert section is not None
        content = section.render("cn")
        assert "混合团队模式" in content

    @pytest.mark.level0
    def test_teammate_returns_none(self):
        assert (
                build_team_workflow_section(
                    role=TeamRole.TEAMMATE,
                    team_mode="default",
                    language="cn",
                )
                is None
        )


class TestTeamLifecycleSection:
    @pytest.mark.level0
    def test_leader_temporary(self):
        section = build_team_lifecycle_section(
            role=TeamRole.LEADER,
            lifecycle="temporary",
            language="cn",
        )
        assert section is not None
        assert section.name == TeamSectionName.LIFECYCLE
        assert section.priority == 14
        content = section.render("cn")
        assert "# 团队生命周期" in content
        assert "clean_team" in content

    @pytest.mark.level0
    def test_leader_persistent(self):
        section = build_team_lifecycle_section(
            role=TeamRole.LEADER,
            lifecycle="persistent",
            language="cn",
        )
        assert section is not None
        content = section.render("cn")
        assert "长期团队" in content

    @pytest.mark.level0
    def test_teammate_returns_none(self):
        assert (
                build_team_lifecycle_section(
                    role=TeamRole.TEAMMATE,
                    lifecycle="temporary",
                    language="cn",
                )
                is None
        )


class TestTeamPrivatePromptInIdentity:
    """The private working agreement is a subsection of the identity content.

    It shares a lifecycle with ``member_name`` (fixed at spawn, constant after,
    different between members) and the same delivery lane, so it is one piece
    of content rather than two.
    """

    @pytest.mark.level0
    def test_private_prompt_nested_under_identity(self):
        section = build_team_identity_section(
            member_name="dev1",
            member_prompt="always write tests",
            language="cn",
        )
        assert section is not None
        content = section.render("cn")
        assert "# 成员身份" in content
        assert "你的 member_name: dev1" in content
        assert "## 私有工作约定" in content
        assert "always write tests" in content

    @pytest.mark.level0
    def test_empty_private_prompt_drops_only_that_subsection(self):
        section = build_team_identity_section(
            member_name="dev1",
            member_prompt="   ",
            language="cn",
        )
        assert section is not None
        content = section.render("cn")
        assert "你的 member_name: dev1" in content
        assert "## 私有工作约定" not in content


class TestTeamExtraSection:
    @pytest.mark.level0
    def test_with_base_prompt(self):
        section = build_team_extra_section(base_prompt="Be concise", language="cn")
        assert section is not None
        assert section.name == TeamSectionName.EXTRA
        assert section.priority == 17
        assert "Be concise" in section.render("cn")

    @pytest.mark.level0
    def test_empty_returns_none(self):
        assert build_team_extra_section(base_prompt=None, language="cn") is None
        assert build_team_extra_section(base_prompt="   ", language="cn") is None


# ---------------------------------------------------------------------------
# Rail
# ---------------------------------------------------------------------------


class _StubAgent:
    """Minimal stand-in exposing the shared system prompt builder."""

    def __init__(self, builder: SystemPromptBuilder) -> None:
        self.system_prompt_builder = builder


class _AttachmentStubAgent(_StubAgent):
    """Production-shaped stub with the shared attachment manager installed."""

    def __init__(self, builder: SystemPromptBuilder) -> None:
        super().__init__(builder)
        self.prompt_attachment_manager = PromptAttachmentManager(language="cn")


class _StubMember:
    """Lightweight stand-in for the SQLModel TeamMember row."""

    def __init__(self, member_name: str, display_name: str, desc: str = "", role: str = "teammate") -> None:
        self.member_name = member_name
        self.display_name = display_name
        self.desc = desc
        self.role = role


class _StubTeam:
    """Lightweight stand-in for the SQLModel Team row."""

    def __init__(self, team_name: str, display_name: str = "", desc: str = "") -> None:
        self.team_name = team_name
        self.display_name = display_name
        self.desc = desc


class _FakeTeamBackend:
    """In-memory TeamBackend that tracks call counts.

    Mirrors the four TeamBackend methods the team-context tracker consumes:
    ``get_team_updated_at``, ``get_members_max_updated_at``, ``get_team_info``,
    ``list_members``. Lets tests assert the probes short-circuit the expensive
    reads while nothing has changed. ``list_members`` excludes the caller, as
    the real backend does.
    """

    def __init__(
            self,
            team: _StubTeam | None = None,
            members: list[_StubMember] | None = None,
            team_mtime: int = 1,
            members_mtime: int = 1,
            hitt_enabled: bool = False,
            self_member_name: str | None = None,
            self_row: _StubMember | None = None,
    ) -> None:
        self._team = team
        self._members: list[_StubMember] = list(members or [])
        # The member's own row, which ``list_members`` excludes. Defaults to a
        # plain row so tests that do not care about identity still get one; a
        # leader before ``build_team`` passes ``self_row=None`` to model "my row
        # does not exist yet".
        if self_row is None and self_member_name is not None:
            self_row = _StubMember(self_member_name, self_member_name)
        self._self_row = self_row
        self._team_mtime = team_mtime
        self._members_mtime = members_mtime
        self._hitt_enabled = hitt_enabled
        self._self_member_name = self_member_name

        self.team_mtime_calls = 0
        self.members_mtime_calls = 0
        self.probe_calls = 0
        self.get_info_calls = 0
        self.list_members_calls = 0

    async def get_team_updated_at(self) -> int:
        self.team_mtime_calls += 1
        return self._team_mtime

    async def get_members_max_updated_at(self) -> int:
        self.members_mtime_calls += 1
        return self._members_mtime

    async def get_team_activity_probe(self) -> tuple[int, int] | None:
        """合并后的单连接活动探针（PM-77 E1）——一次调用顶替原来两个探针。"""
        self.team_mtime_calls += 1
        self.members_mtime_calls += 1
        self.probe_calls += 1
        return (self._team_mtime, self._members_mtime)

    async def get_team_info(self):
        self.get_info_calls += 1
        return self._team

    async def list_members(self):
        self.list_members_calls += 1
        return [member for member in self._members if member.member_name != self._self_member_name]

    async def get_member(self, member_name: str):
        """Return this member's own row; None until it has been registered."""
        if self._self_row is not None and self._self_row.member_name == member_name:
            return self._self_row
        return next((m for m in self._members if m.member_name == member_name), None)

    def hitt_enabled(self) -> bool:
        """The rail probes this at init to gate the static HITT contract."""
        return self._hitt_enabled

    # -- Mutators used by tests ----------------------------------------------

    def set_team(self, team: _StubTeam | None, mtime: int) -> None:
        self._team = team
        self._team_mtime = mtime

    def add_member(self, member: _StubMember, mtime: int) -> None:
        self._members.append(member)
        self._members_mtime = mtime

    def register_self(self, member: _StubMember, mtime: int) -> None:
        """Write the member's own row, as ``build_team`` / spawn does."""
        self._self_row = member
        self._members_mtime = mtime

    def remove_member(self, member_name: str, mtime: int) -> None:
        self._members = [m for m in self._members if m.member_name != member_name]
        self._members_mtime = mtime


def _leader_rail(backend: _FakeTeamBackend | None = None, **overrides) -> TeamPolicyRail:
    """Build a leader rail with the defaults most tests want."""
    kwargs = {
        "role": TeamRole.LEADER,
        "member_prompt": "PM",
        "member_name": "leader1",
        "lifecycle": "temporary",
        "language": "cn",
        "team_backend": backend,
    }
    kwargs.update(overrides)
    return TeamPolicyRail(**kwargs)


class TestTeamPolicyRailStaticSections:
    """Static-only behaviour (team_backend is None): the rail still registers
    role / workflow / lifecycle / extra without touching the DB."""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_leader_rail_registers_static_sections_without_backend(self):
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)

        rail = _leader_rail(base_prompt="Stay sharp")
        rail.init(agent)
        await rail.before_model_call(_StubContext())

        sections = builder.get_all_sections()
        for name in (
                TeamSectionName.ROLE,
                TeamSectionName.WORKFLOW,
                TeamSectionName.LIFECYCLE,
                TeamSectionName.EXTRA,
        ):
            assert name in sections
        # The per-member content never enters the builder.
        assert TeamSectionName.IDENTITY not in sections

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_teammate_rail_omits_leader_only_sections(self):
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)

        rail = TeamPolicyRail(
            role=TeamRole.TEAMMATE,
            member_prompt="Coder",
            member_name="dev1",
            lifecycle="temporary",
            language="cn",
            base_prompt=None,
        )
        rail.init(agent)
        await rail.before_model_call(_StubContext())

        sections = builder.get_all_sections()
        assert TeamSectionName.WORKFLOW not in sections
        assert TeamSectionName.LIFECYCLE not in sections
        assert TeamSectionName.EXTRA not in sections
        assert TeamSectionName.ROLE in sections
        assert TeamSectionName.IDENTITY not in sections


class TestTeamPolicyRailTeamContext:
    """Team state is delivered into the conversation, not the system prompt.

    Production uses role=system attachment snapshot/delta history. The legacy
    no-manager stubs below retain their user-message fallback coverage.
    """

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_production_manager_uses_system_history_without_a_second_user_message(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev", "Coder")],
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _AttachmentStubAgent(builder)
        rail = _leader_rail(backend)
        rail.init(agent)
        ctx = _StubContext()
        batch = ["ship it"]
        ctx.inputs = UserMessageInputs(parts=batch, source="query")

        await rail.on_user_message(ctx)
        snapshot = await agent.prompt_attachment_manager.sync_to_context(
            ctx.context,
            _SESSION_ID,
        )
        for callback in ctx.extra.pop(PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY):
            await callback()
        user_message = UserMessage(content="\n".join(batch))
        await ctx.context.add_messages(user_message)

        assert batch == ["ship it"]
        assert ctx.context.messages == [snapshot, user_message]
        assert isinstance(snapshot, UserMessage)
        assert snapshot.content.startswith("<system-reminder>\n")
        assert "以下内容不是用户的意图" in snapshot.content
        assert snapshot.content.endswith("\n</system-reminder>")
        assert "<prompt-attachment" not in snapshot.content
        assert "<team-context>" in snapshot.content
        assert "member_name: leader1" in snapshot.content

        snapshot_content = snapshot.content
        await ctx.context.add_messages(AssistantMessage(content="calling tool"))
        await ctx.context.add_messages(ToolMessage(content="done", tool_call_id="c1"))
        backend.add_member(_StubMember("dev2", "Newbie"), mtime=2)
        await rail.before_model_call(ctx)
        delta = await agent.prompt_attachment_manager.sync_to_context(
            ctx.context,
            _SESSION_ID,
        )
        for callback in ctx.extra.pop(PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY):
            await callback()

        assert isinstance(delta, UserMessage)
        assert ctx.context.messages[-2].role == "tool"
        assert ctx.context.messages[-1] == delta
        assert "<prompt-attachment" not in delta.content
        assert delta.content.startswith("<system-reminder>\n")
        assert delta.content.endswith("\n</system-reminder>")
        assert "动态上下文已经变化" in delta.content
        assert "roster-change" in delta.content
        assert snapshot.content == snapshot_content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_state_rides_the_input_not_the_prompt(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev", "Coder")],
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend)
        rail.init(agent)

        ctx = _StubContext()
        message = await _admit(rail, ctx, "ship it")

        # Prepended into the input itself; no extra message appeared.
        assert len(ctx.context.messages) == 1
        assert message.content.endswith("ship it")
        assert "<team-context>" in message.content
        assert "你的 member_name: leader1" in message.content
        assert "# 团队信息" in message.content
        assert '<team-event kind="roster">' in message.content
        assert "member_name=dev1" in message.content

        # And none of it leaked into the cache-stable system prompt.
        await rail.before_model_call(ctx)
        prompt = builder.build()
        assert "# 团队信息" not in prompt
        assert "# 成员关系" not in prompt
        assert "你的 member_name" not in prompt
        assert "PM" not in prompt
        logger.info("Team state delivered on the admitted input")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_only_the_first_input_carries_it(self):
        """State is consumed by whichever input is admitted first."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        first = await _admit(rail, ctx, "<team-inbound>报数任务已发布</team-inbound>")
        second = await _admit(rail, ctx, "[STEERING] task board", source="steering")

        assert "<team-context>" in first.content
        assert first.content.endswith("<team-inbound>报数任务已发布</team-inbound>")
        assert "<team-context>" not in second.content
        assert second.content == "[STEERING] task board"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_state_appearing_mid_tool_loop_is_appended(self):
        """A leader builds its team mid-round; the next input may be far away."""
        backend = _FakeTeamBackend(team=None, members=[], team_mtime=0, members_mtime=0)
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend, member_prompt="")
        rail.init(agent)

        ctx = _StubContext()
        query = await _admit(rail, ctx, "build me a team")
        await rail.before_model_call(ctx)
        # Nothing exists yet, so the input was left alone.
        assert query.content == "build me a team"
        assert len(ctx.context.messages) == 1

        # The round runs build_team through a tool call.
        ctx.context.messages.append(AssistantMessage(content="calling build_team"))
        ctx.context.messages.append(ToolMessage(content="Team created", tool_call_id="c1"))
        backend.set_team(_StubTeam("Beta", "报数小队", "count off"), mtime=7)
        backend.register_self(_StubMember("leader1", "队长"), mtime=7)
        await rail.before_model_call(ctx)

        assert len(ctx.context.messages) == 4
        tail = ctx.context.messages[-1]
        assert tail.role == "user"
        assert tail.content.count("<team-context>") == 1
        assert "你的 member_name: leader1" in tail.content
        assert "你的 display_name: 队长" in tail.content
        assert "# 团队信息" in tail.content
        assert "报数小队" in tail.content
        # Everything that was already history is untouched.
        assert ctx.context.messages[0].content == "build me a team"
        assert ctx.context.messages[2].content == "Team created"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_workspace_paths_alone_do_not_announce_a_team(self):
        """The workspace paths must not fabricate a team-info block pre-build.

        They are constructor arguments and always available, so an ungated
        team-info block renders with nothing but the workspace in it — and the
        real one follows moments later once ``build_team`` runs.
        """
        backend = _FakeTeamBackend(team=None, members=[], team_mtime=0, members_mtime=0)
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(
            backend,
            member_prompt="",
            team_workspace_mount=".team/beta/",
            team_workspace_path="/abs/team-workspace",
        )
        rail.init(agent)

        ctx = _StubContext()
        query = await _admit(rail, ctx, "build me a team")
        assert query.content == "build me a team"

        backend.set_team(_StubTeam("Beta", "报数小队", "count off"), mtime=7)
        backend.register_self(_StubMember("leader1", "队长"), mtime=7)
        second = await _admit(rail, ctx, "go")

        assert second.count("<team-context>") == 1 if isinstance(second, str) else True
        assert second.content.count("<team-context>") == 1
        assert "# 团队信息" in second.content
        assert "`.team/beta/`" in second.content
        assert _team_texts(ctx).count("# 团队信息") == 1

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_identity_and_team_info_share_one_block(self):
        """Both are standing facts; two adjacent <team-context> say one thing twice."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "报数小队", "count off"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        message = await _admit(rail, ctx, "go")

        assert message.content.count("<team-context>") == 1
        assert "# 成员身份" in message.content
        assert "# 团队信息" in message.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_identity_carries_both_names_from_the_db_row(self):
        """Peers list members by both names, and the row is what they see."""
        backend = _FakeTeamBackend(
            self_member_name="dev1",
            self_row=_StubMember("dev1", "成员一"),
        )
        rail = TeamPolicyRail(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            display_name="spec-time default",
            member_workspace_path="/ws/dev1",
            member_prompt="报数要快",
            language="cn",
            team_backend=backend,
        )
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        message = await _admit(rail, ctx, "go")

        assert "你的 member_name: dev1" in message.content
        assert "你的 display_name: 成员一" in message.content
        assert "spec-time default" not in message.content
        assert "你的私有工作区: `/ws/dev1`" in message.content
        assert "## 私有工作约定" in message.content
        assert "报数要快" in message.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_unchanged_probes_deliver_nothing(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        await _admit(rail, ctx, "go")
        second = await _admit(rail, ctx, "still going")
        await rail.before_model_call(ctx)

        assert backend.get_info_calls == 1
        assert backend.list_members_calls == 1
        assert second.content == "still going"
        assert len(ctx.context.messages) == 2

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_roster_change_is_a_delta_and_leaves_history_alone(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        snapshot = await _admit(rail, ctx, "go")
        snapshot_body = snapshot.content
        assert '<team-event kind="roster">' in snapshot_body

        backend.add_member(_StubMember("dev2", "Newbie", "fresh"), mtime=2)
        backend.remove_member("dev1", mtime=3)
        delta = await _admit(rail, ctx, "next")

        assert '<team-event kind="roster-change">' in delta.content
        assert "[加入] member_name=dev2" in delta.content
        assert "[退出] member_name=dev1" in delta.content
        assert '<team-event kind="roster">' not in delta.content
        assert ctx.context.messages[0].content == snapshot_body

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_roster_messages_carry_the_announcement_note(self):
        """Without it members greet every new peer and burn a round each way."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        snapshot = await _admit(rail, ctx, "go")
        assert '<team-note kind="announcement-only">' in snapshot.content
        assert "不要" in snapshot.content
        # The note belongs to the roster event, so it is nested inside it.
        assert snapshot.content.index("<team-note") < snapshot.content.index("</team-event>")

        backend.add_member(_StubMember("dev2", "Newbie"), mtime=2)
        delta = await _admit(rail, ctx, "next")
        assert '<team-note kind="announcement-only">' in delta.content
        assert "不要" in delta.content
        assert delta.content.index("<team-note") < delta.content.index("</team-event>")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_rebuilt_rail_does_not_resend(self):
        """The rail is rebuilt every round, so the baseline must be persisted."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        session = _StubSession()

        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        ctx = _StubContext(session=session)
        first = await _admit(rail, ctx, "go")
        assert "<team-context>" in first.content
        assert session.state[TEAM_CONTEXT_STATE_KEY]["identity_emitted"] is True
        assert session.commits >= 1

        rebuilt = _leader_rail(backend)
        rebuilt.init(_StubAgent(SystemPromptBuilder(language="cn")))
        next_ctx = _StubContext(session=session)
        second = await _admit(rebuilt, next_ctx, "second round")
        assert second.content == "second round"

        # Losing the baseline (a fresh session) starts the announcements over.
        fresh = _leader_rail(backend)
        fresh.init(_StubAgent(SystemPromptBuilder(language="cn")))
        fresh_ctx = _StubContext(session=_StubSession("s2"))
        third = await _admit(fresh, fresh_ctx, "third")
        assert "<team-context>" in third.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_team_workspace_paths_ride_the_team_info_block(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(
            backend,
            team_workspace_mount=".team/beta/",
            team_workspace_path="/abs/team-workspace",
        )
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        first = await _admit(rail, ctx, "go")
        assert "`.team/beta/`" in first.content
        assert "/abs/team-workspace" in first.content

        # A renamed team is announced again rather than rewritten in place.
        backend.set_team(_StubTeam("Beta-renamed", "Test"), mtime=99)
        second = await _admit(rail, ctx, "next")
        assert "Beta-renamed" in second.content
        assert "`.team/beta/`" in second.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_static_sections_stay_in_the_builder(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("T1", "D"),
            members=[_StubMember("dev1", "D")],
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend, base_prompt=None)
        rail.init(agent)
        await rail.before_model_call(_StubContext())

        prompt = builder.build()
        idx_role = prompt.index("# 团队角色")
        idx_workflow = prompt.index("# 工作流程")
        idx_lifecycle = prompt.index("# 团队生命周期")
        assert idx_role < idx_workflow < idx_lifecycle

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_uninit_removes_static_sections(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("T", "D"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend)
        rail.init(agent)
        await rail.before_model_call(_StubContext())
        assert builder.has_section(TeamSectionName.ROLE)

        rail.uninit(agent)
        for name in (
                TeamSectionName.ROLE,
                TeamSectionName.WORKFLOW,
                TeamSectionName.LIFECYCLE,
                TeamSectionName.EXTRA,
        ):
            assert not builder.has_section(name)


class TestTeamPolicyRailHitt:
    """HITT contract is a static builder section gated on ``hitt_enabled``; the
    human roster is folded into the roster message as a ``[human]`` tag.

    The tag is gated on the viewer: LEADER / HUMAN_AGENT always, TEAMMATE only
    when ``expose_human_agents_to_teammates`` is set (F_18 privacy default).
    """

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_contract_in_builder_and_human_tagged_in_roster(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("alice", "Alice", role="human_agent")],
            hitt_enabled=True,
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend)
        rail.init(agent)
        ctx = _StubContext()
        message = await _admit(rail, ctx, "go")
        await rail.before_model_call(ctx)

        assert builder.has_section(TeamSectionName.HITT)
        assert "禁止" in builder.get_section(TeamSectionName.HITT).render("cn")
        body = message.content
        assert "member_name=alice" in body
        assert "[human]" in body
        logger.info("HITT contract in builder; human tagged in the roster message")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_no_hitt_contract_when_disabled(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("dev1", "Dev")],
            hitt_enabled=False,
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend, member_prompt="")
        rail.init(agent)
        await rail.before_model_call(_StubContext())
        assert not builder.has_section(TeamSectionName.HITT)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_teammate_default_hides_human_tag(self):
        """Default teammate (expose=False) sees no ``[human]`` tag (F_18)."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("alice", "Alice", role="human_agent")],
            hitt_enabled=True,
            self_member_name="dev1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = TeamPolicyRail(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            language="cn",
            team_backend=backend,
        )
        rail.init(agent)
        ctx = _StubContext()
        body = (await _admit(rail, ctx, "go")).content
        assert "member_name=alice" in body
        assert "[human]" not in body

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_teammate_expose_shows_human_tag(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[_StubMember("alice", "Alice", role="human_agent")],
            hitt_enabled=True,
            self_member_name="dev1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = TeamPolicyRail(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            language="cn",
            team_backend=backend,
            expose_human_agents_to_teammates=True,
        )
        rail.init(agent)
        ctx = _StubContext()
        assert "[human]" in (await _admit(rail, ctx, "go")).content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_uninit_strips_hitt_contract_from_builder(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[],
            hitt_enabled=True,
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend, member_prompt="")
        rail.init(agent)
        await rail.before_model_call(_StubContext())
        assert builder.has_section(TeamSectionName.HITT)
        rail.uninit(agent)
        assert not builder.has_section(TeamSectionName.HITT)


class TestTagNoticeInclusion:
    """Every member — in-process or external CLI — reads the same XML tags.

    Team state now travels as ``<team-context>`` / ``<team-event>`` inside the
    conversation for both, so the notice is unconditional and there is no
    separate attachment notice left to gate.
    """

    @pytest.mark.level1
    def test_static_sections_always_include_inbound_tags(self):
        secs = build_team_static_sections(role=TeamRole.LEADER, member_name="l", language="cn")
        names = {s.name for s in secs}
        assert TeamSectionName.INBOUND_TAGS in names

    @pytest.mark.level1
    def test_inbound_tags_document_every_team_state_tag(self):
        # Every tag the member can receive must be named in the notice,
        # otherwise the LLM meets an XML element nothing introduced.
        secs = build_team_static_sections(role=TeamRole.LEADER, member_name="l", language="cn")
        section = next(s for s in secs if s.name == TeamSectionName.INBOUND_TAGS)
        for language in ("cn", "en"):
            content = section.render(language)
            assert "<team-context>" in content
            assert "roster-change" in content

    @pytest.mark.level1
    def test_external_cli_prompt_has_inbound_tags(self):
        prompt = build_team_member_system_prompt(role=TeamRole.LEADER, member_name="l", language="cn")
        assert "team-inbound" in prompt
        assert "prompt-attachment" not in prompt

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_rail_static_sections_include_the_notice(self):
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = TeamPolicyRail(role=TeamRole.LEADER, member_name="l", language="cn")
        rail.init(agent)
        await rail.before_model_call(_StubContext())
        assert TeamSectionName.INBOUND_TAGS in builder.get_all_sections()


class TestMemberSpecificInclusion:
    """The per-member section is inlined only for external CLI members.

    ``team_identity`` (member_name + private working agreement) differs between
    members, so in-process members receive it as a conversation message and the
    whole team shares one cacheable system-prompt prefix. An external CLI prompt
    is a standalone per-member snapshot with no conversation at launch, so it
    inlines it.
    """

    @pytest.mark.level1
    def test_static_sections_omit_member_specific_by_default(self):
        secs = build_team_static_sections(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            member_prompt="ship small PRs",
            language="cn",
        )
        names = {s.name for s in secs}
        assert TeamSectionName.IDENTITY not in names

    @pytest.mark.level1
    def test_static_sections_include_member_specific_when_flagged(self):
        secs = build_team_static_sections(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            member_prompt="ship small PRs",
            language="cn",
            include_member_specific=True,
        )
        names = {s.name for s in secs}
        assert TeamSectionName.IDENTITY in names

    @pytest.mark.level1
    def test_external_cli_prompt_inlines_member_specific(self):
        prompt = build_team_member_system_prompt(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            member_prompt="ship small PRs",
            language="cn",
        )
        assert "你的 member_name: dev1" in prompt
        assert "ship small PRs" in prompt


class TestTeamPolicyRailSnapshotCollapse:
    """Superseded task boards are dropped as whole inputs before the join.

    Both input queues hand a busy member everything that piled up as one batch,
    so several full board surveys can arrive together — all but the newest
    already describing a board that no longer exists.
    """

    @staticmethod
    def _rail(role: TeamRole, backend: _FakeTeamBackend | None = None) -> TeamPolicyRail:
        """Build a rail in the given team role."""
        return TeamPolicyRail(role=role, member_name="dev1", language="cn", team_backend=backend)

    @staticmethod
    def _board(body: str) -> str:
        """Render one queued task-board input the way TaskBoardHandler does."""
        return render_event(kind="task-board", body=body)

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_teammate_keeps_only_the_newest_board(self):
        rail = self._rail(TeamRole.TEAMMATE)
        ctx = _StubContext()

        body = (
            await _admit(
                rail,
                ctx,
                self._board("one task"),
                self._board("two tasks"),
                self._board("three tasks"),
            )
        ).content

        assert body.count("<team-event") == 1
        assert "three tasks" in body
        assert "one task" not in body
        logger.info("teammate batch collapsed to: %s", body)

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_leader_boards_are_left_untouched(self):
        """The leader reads the sequence of boards, not just the latest one.

        Its board is the team's whole incomplete workload, and which task
        appeared or moved between two surveys is exactly the signal it uses to
        decide whether to re-plan or conclude.
        """
        rail = self._rail(TeamRole.LEADER)
        ctx = _StubContext()

        body = (
            await _admit(
                rail,
                ctx,
                self._board("one task"),
                self._board("two tasks"),
                self._board("three tasks"),
            )
        ).content

        assert body.count("<team-event") == 3
        assert "one task" in body
        assert "two tasks" in body

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_a_lone_board_is_never_dropped(self):
        rail = self._rail(TeamRole.TEAMMATE)
        ctx = _StubContext()

        body = (await _admit(rail, ctx, self._board("only board"))).content

        assert "only board" in body

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_only_snapshot_inputs_are_dropped(self):
        rail = self._rail(TeamRole.TEAMMATE)
        ctx = _StubContext()

        body = (
            await _admit(
                rail,
                ctx,
                render_event(kind="roster-change", body="alice joined"),
                self._board("stale board"),
                render_event(kind="stale-claim", body="task idle", task_id="t-1"),
                self._board("fresh board"),
                source="steering",
                prefix="[STEERING] ",
            )
        ).content

        assert "stale board" not in body
        assert "fresh board" in body
        # A roster delta and a per-task nudge each carry something no other
        # entry repeats, so neither may be dropped.
        assert "alice joined" in body
        assert "task idle" in body
        assert body.startswith("[STEERING] ")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_dropping_runs_before_team_context_is_prepended(self):
        """Team state must end up in front of the *surviving* inputs."""
        backend = _FakeTeamBackend(
            team=_StubTeam("t1", "T1"),
            members=[_StubMember("alice", "Alice", desc="peer")],
            self_member_name="dev1",
        )
        rail = self._rail(TeamRole.TEAMMATE, backend)
        ctx = _StubContext()

        body = (
            await _admit(
                rail,
                ctx,
                self._board("stale board"),
                self._board("fresh board"),
                source="steering",
            )
        ).content

        assert "<team-context>" in body
        assert body.index("<team-context>") < body.index("fresh board")
        assert "stale board" not in body


class TestTeamContextActivityProbe:
    """team-info 与 roster 的 mtime 探针合并为单连接一次读；
    读失败 fail-open——本轮跳过刷新、基线不推进、成员回合不炸。"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_single_probe_call_per_pending_text(self):
        """一次 pending_text 只发一次合并探针，不再两次独立探针。"""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "报数小队", "count off"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        ctx = _StubContext()
        await _admit(rail, ctx, "go")

        assert backend.probe_calls == 1
        assert backend.team_mtime_calls == 1  # 合并探针内部顶替（不叠旧探针）
        assert backend.members_mtime_calls == 1

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_exhausted_signature_rerenders_roster_without_mtime_change(self):
        """耗尽态只在内存，不 bump mtime；签名变化仍要补一次 roster 增量。"""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "报数小队", "count off"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        backend.is_member_exhausted = lambda name: False
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        session = _StubSession()
        first = await _admit(rail, _StubContext(session=session), "go")
        assert "dev1" in first.content
        assert "[exhausted]" not in first.content

        backend.is_member_exhausted = lambda name: name == "dev1"
        message = await _admit(rail, _StubContext(session=session), "next")
        assert "[exhausted]" in message.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_probe_failure_skips_refresh_without_raising(self):
        """探针读失败（None）：回合照常，team-info/roster 本轮跳过且基线不推进——
        下一轮探针恢复时照常在同一 mtime 上重新刷新。"""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "报数小队", "count off"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        session = _StubSession()

        backend.get_team_activity_probe = AsyncMock(return_value=None)
        ctx = _StubContext(session=session)
        first = await _admit(rail, ctx, "go")
        # 身份段不受影响；团队信息/花名册被跳过，回合不炸
        assert "# 成员身份" in first.content
        assert "# 团队信息" not in first.content
        assert TEAM_CONTEXT_STATE_KEY not in session.state or (
                "team_info_mtime" not in session.state[TEAM_CONTEXT_STATE_KEY]
        )
        assert backend.get_info_calls == 0

        # 探针恢复：下一轮正常刷新
        backend.get_team_activity_probe = AsyncMock(return_value=(1, 1))
        second = await _admit(rail, _StubContext(session=session), "next")
        assert "# 团队信息" in second.content
        assert backend.get_info_calls == 1

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_probe_raise_skips_refresh_without_raising(self):
        """后端封装未带重试、探针直接抛异常：同样 fail-open 不炸回合。"""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "报数小队", "count off"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        backend.get_team_activity_probe = AsyncMock(side_effect=RuntimeError("pool exhausted"))

        ctx = _StubContext()
        message = await _admit(rail, ctx, "go")
        assert "# 成员身份" in message.content
        assert "# 团队信息" not in message.content
        assert backend.get_info_calls == 0

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_refetch_failure_keeps_baseline_unadvanced(self):
        """探针成功但全量回读失败：本轮跳过该段、mtime 基线不推进，
        下一轮在同一 mtime 上重试（不会永久丢一次名册变更）。"""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "报数小队", "count off"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        session = _StubSession()

        backend.get_team_info = AsyncMock(side_effect=RuntimeError("database is locked"))
        ctx = _StubContext(session=session)
        first = await _admit(rail, ctx, "go")
        assert "# 团队信息" not in first.content
        assert "# 成员身份" in first.content  # 身份段不受影响
        # 花名册段独立：roster 探针成功则照常渲染（两段互不连坐）
        assert "dev1" in first.content

        # 回读恢复后下一轮补发团队信息
        backend.get_team_info = AsyncMock(return_value=backend._team)
        second = await _admit(rail, _StubContext(session=session), "next")
        assert "# 团队信息" in second.content
