# coding: utf-8

"""Tests for TeamPolicyRail: static sections plus team-state delivery."""

from __future__ import annotations

import re

import pytest

from openjiuwen.agent_teams.prompts import (
    TeamSectionName,
    build_leader_policy_disclosure,
    build_team_extra_section,
    build_team_lifecycle_section,
    build_team_member_system_prompt,
    build_team_role_section,
    build_team_static_sections,
    build_team_task_state_section,
    build_team_workflow_section,
    load_template,
)
from openjiuwen.agent_teams.experts.bound_group import BoundAgentGroup
from openjiuwen.agent_teams.inbound_render import render_event
from openjiuwen.agent_teams.rails import TeamPolicyRail
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.team_context import TEAM_CONTEXT_STATE_KEY
from openjiuwen.core.foundation.llm import AssistantMessage, ToolMessage, UserMessage
from openjiuwen.core.single_agent.rail.base import SteeringDrainInputs, UserMessageInputs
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


# Every admitted input is stamped with a current-time anchor (F_24).
_CLOCK_PATTERN = re.compile(r'<team-clock now="\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}( [+-]\d{2}:\d{2})?"/>')


def _without_clock(text: str) -> str:
    """Drop the one clock anchor an admitted message carries, with its separator."""
    return _CLOCK_PATTERN.sub("", text, count=1).removeprefix("\n")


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


async def _sync_attachments(agent, ctx: _StubContext) -> UserMessage | None:
    """Sync attachments the way ``ReActAgent`` does, delivery callbacks included."""
    message = await agent.prompt_attachment_manager.sync_to_context(ctx.context, _SESSION_ID)
    for callback in ctx.extra.pop(PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY, []):
        await callback()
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


class TestTeamTaskStateSection:
    """The task state machine has one template per dispatch mode (F_76).

    The two modes differ on more than wording: who drives
    ``pending -> in_progress``, and whether a verify gate exists at all.
    """

    @pytest.mark.level0
    def test_autonomous_state_machine(self):
        section = build_team_task_state_section(
            role=TeamRole.LEADER,
            dispatch_mode="autonomous",
            language="cn",
        )
        assert section is not None
        assert section.name == TeamSectionName.TASK_STATE
        assert section.priority == 16
        content = section.render("cn")
        assert "# 任务状态流转" in content
        assert "自主认领" in content

    @pytest.mark.level0
    def test_scheduled_state_machine(self):
        section = build_team_task_state_section(
            role=TeamRole.LEADER,
            dispatch_mode="scheduled",
            language="cn",
        )
        assert section is not None
        content = section.render("cn")
        assert "调度指派模式" in content
        assert "in_review" in content

    @pytest.mark.level1
    def test_autonomous_never_mentions_the_verify_gate(self):
        """The regression guard for the mode-neutral wording of 1208ed1d.

        An autonomous ``create_task`` has no ``reviewer`` parameter, and the
        mode has no scheduling runtime to summon reviewers — a task pushed into
        ``in_review`` there stalls forever. The template therefore does not
        *describe* the gate, not even to warn about it: naming a capability
        that does not exist is what makes a model reach for it. Same rule as
        the fork section vanishing when ``enable_fork`` is off.
        """
        for language in ("cn", "en"):
            autonomous = build_team_task_state_section(
                role=TeamRole.LEADER,
                dispatch_mode="autonomous",
                language=language,
            ).render(language)
            scheduled = build_team_task_state_section(
                role=TeamRole.LEADER,
                dispatch_mode="scheduled",
                language=language,
            ).render(language)

            for absent in ("reviewer", "in_review", "verify_task", "验证"):
                assert absent not in autonomous, f"{language}: autonomous leaks {absent!r}"
            # Scheduled keeps the whole gate.
            assert "create_task(reviewer" in scheduled
            assert "in_review" in scheduled

    @pytest.mark.level1
    def test_leader_policy_carries_no_state_machine(self):
        """The section moved out of leader_policy — it must not linger there."""
        for language in ("cn", "en"):
            policy = load_template("leader_policy", language).content
            assert "in_review" not in policy
            assert "reviewer" not in policy

    @pytest.mark.level0
    def test_teammate_returns_none(self):
        assert (
            build_team_task_state_section(
                role=TeamRole.TEAMMATE,
                dispatch_mode="scheduled",
                language="cn",
            )
            is None
        )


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

    def __init__(
        self,
        member_name: str,
        display_name: str,
        desc: str = "",
        role: str = "teammate",
        prompt: str = "",
    ) -> None:
        self.member_name = member_name
        self.display_name = display_name
        self.desc = desc
        self.role = role
        # Mirrors the overlay-merged ``prompt`` on the real row; empty falls
        # back to the constructor snapshot in ``_identity_body``.
        self.prompt = prompt


class _StubTeam:
    """Lightweight stand-in for the SQLModel Team row."""

    def __init__(self, team_name: str, display_name: str = "", desc: str = "") -> None:
        self.team_name = team_name
        self.display_name = display_name
        self.desc = desc


class _FakeTeamBackend:
    """In-memory TeamBackend that tracks call counts.

    Mirrors the TeamBackend methods the team-context tracker consumes:
    ``get_team_updated_at``, ``get_members_max_updated_at``, ``get_team_info``,
    ``list_members``, plus the single-member ``get_member_updated_at_state`` /
    ``stamp_member_prompt_updated_at`` pair the identity-body first-emit path
    records ``member_prompt_mtime`` through. Lets tests assert the probes
    short-circuit the expensive reads while nothing has changed.
    ``list_members`` excludes the caller, as the real backend does.
    """

    def history_restored(self) -> bool:
        return False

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
        # The team name the real backend exposes; the policy build target
        # reads it for matching/log attribution.
        self.team_name = team.team_name if team is not None else ""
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
        self._fork_enabled = False
        self._self_member_name = self_member_name

        self.team_mtime_calls = 0
        self.members_mtime_calls = 0
        self.get_info_calls = 0
        self.list_members_calls = 0

    async def get_team_updated_at(self) -> int:
        self.team_mtime_calls += 1
        return self._team_mtime

    def model_group_label(self) -> str | None:
        """A plain model pool: the leader roster names no models."""
        return None

    async def get_team_updated_at_state(self) -> tuple[int, bool]:
        """Team-card mtime probe the team-info block's re-announce records.

        Returns a stable ``(self._team_mtime, True)`` so the re-announce path
        does not fire between rounds — this fake exercises the rail's delivery
        plumbing, not the team-card-evolution re-announce semantics. Mirrors
        :meth:`get_member_updated_at_state` at the team level.
        """
        return self._team_mtime, True

    async def stamp_team_card_updated_at(self, ts: int) -> None:
        """No-op: the stable probe above never signals a blank field."""
        return None

    async def get_members_max_updated_at(self) -> int:
        self.members_mtime_calls += 1
        return self._members_mtime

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

    async def get_member_updated_at_state(
        self, member_name: str, field: str
    ) -> tuple[int, bool]:
        """Single-member mtime probe the identity body's first-emit records.

        Returns a stable ``(0, True)`` — mirrors a member with no
        ``member_prompt.md`` (evolution off), so the re-announce path does
        not fire. This fake exercises the rail's delivery plumbing, not
        prompt-evolution semantics.
        """
        return 0, True

    async def stamp_member_prompt_updated_at(self, member_name: str, ts: int) -> None:
        """No-op: the stable probe above never signals a blank field."""
        return None

    def hitt_enabled(self) -> bool:
        """The rail probes this at init to gate the static HITT contract."""
        return self._hitt_enabled

    def member_messaging_enabled(self) -> bool:
        """The rail probes this at init to gate the scheduled messaging rule (F_126)."""
        return False

    def member_subtasks_enabled(self) -> bool:
        """The rail probes this at init to gate the scheduled subtask rule (F_128)."""
        return False

    def fork_enabled(self) -> bool:
        """Whether the team's fork capability is on (gates the identity block)."""
        return self._fork_enabled

    # -- Mutators used by tests ----------------------------------------------

    def set_fork_enabled(self, enabled: bool) -> None:
        self._fork_enabled = enabled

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
    """Static-only behaviour (team_backend is None): the rail registers the
    leader's bootstrap + extra, and the full static set for everyone else."""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_leader_rail_registers_only_bootstrap_and_extra(self):
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)

        rail = _leader_rail(base_prompt="Stay sharp")
        rail.init(agent)
        await rail.before_model_call(_StubContext())

        sections = builder.get_all_sections()
        # F_76: the leader's prefix is the routing bootstrap plus the caller's
        # own instructions. Every collaboration convention is disclosed by the
        # build_team result instead.
        assert set(sections) == {TeamSectionName.BOOTSTRAP, TeamSectionName.EXTRA}
        for name in (
            TeamSectionName.ROLE,
            TeamSectionName.WORKFLOW,
            TeamSectionName.LIFECYCLE,
            TeamSectionName.DISPATCH,
            TeamSectionName.INBOUND_TAGS,
        ):
            assert name not in sections

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_leader_rail_hides_swarmflow_unless_the_tool_is_wired(self):
        # The rail takes the same signal the tool factory gates the swarmflow
        # tool on, so a leader without the tool never reads about it.
        for swarmflow_enabled in (False, True):
            builder = SystemPromptBuilder(language="cn")
            agent = _StubAgent(builder)

            rail = _leader_rail(swarmflow_enabled=swarmflow_enabled)
            rail.init(agent)
            await rail.before_model_call(_StubContext())

            bootstrap = builder.get_all_sections()[TeamSectionName.BOOTSTRAP].render("cn")
            assert ("swarmflow" in bootstrap.lower()) is swarmflow_enabled

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_leader_rail_names_the_bound_group_only_under_scheduled_dispatch(self):
        rendered: dict[str, str | None] = {}
        for dispatch_mode in ("scheduled", "autonomous"):
            builder = SystemPromptBuilder(language="cn")
            rail = _leader_rail(dispatch_mode=dispatch_mode, bound_group_name="designer")
            rail.init(_StubAgent(builder))
            await rail.before_model_call(_StubContext())
            section = builder.get_all_sections().get(TeamSectionName.BOUND_GROUP)
            rendered[dispatch_mode] = section.render("cn") if section is not None else None

        assert rendered["autonomous"] is None, "autonomous dispatch keeps the unscoped expert view"
        text = rendered["scheduled"]
        assert "`designer`" in text
        assert 'spawn_expert(expert=<成员名>, group="designer")' in text
        assert "{{" not in text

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


class TestTeamPolicyRailFrameworkBootstrap:
    """A framework-built team's leader (F_122): prebuilt opening in the prefix,
    the policy delivered as a ``<team-policy>`` block ahead of the first input."""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_framework_leader_prefix_is_prebuilt_opening_plus_extra(self):
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)

        rail = _leader_rail(dispatch_mode="scheduled", bootstrap_mode="framework", base_prompt="Stay sharp")
        rail.init(agent)
        await rail.before_model_call(_StubContext())

        sections = builder.get_all_sections()
        assert set(sections) == {TeamSectionName.PREBUILT, TeamSectionName.EXTRA}
        opening = sections[TeamSectionName.PREBUILT].render("cn")
        # The team exists: no routing to build_team, and no policy in the prefix.
        assert "调用 `build_team`" not in opening
        assert "没有 `build_team` 这一步" in opening
        assert "任务下发（调度指派模式）" not in builder.build()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_framework_leader_receives_the_policy_ahead_of_its_first_input(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Generic team"),
            members=[_StubMember("dev1", "Dev", "Coder")],
            self_member_name="leader1",
        )
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend, dispatch_mode="scheduled", bootstrap_mode="framework")
        rail.init(agent)
        ctx = _StubContext()

        batch = ["research the market"]
        ctx.inputs = UserMessageInputs(parts=batch, source="query")
        await rail.on_user_message(ctx)

        # Team context, then the policy, then the roster, then the clock — all
        # ahead of what the user typed.
        delivered = batch[0]
        assert "<team-context>" in delivered
        assert "<team-policy>" in delivered
        assert delivered.index("<team-context>") < delivered.index("<team-policy>")
        assert delivered.index("<team-policy>") < delivered.index('<team-event kind="roster">')
        assert batch[-1] == "research the market"
        expected = build_leader_policy_disclosure(
            lifecycle="temporary",
            dispatch_mode="scheduled",
            language="cn",
        )
        assert expected in delivered
        assert "任务下发（调度指派模式）" in delivered

        # Delivered once: the next input carries no second copy.
        second = ["and the competitors"]
        ctx.inputs = UserMessageInputs(parts=second, source="query")
        await rail.on_user_message(ctx)
        assert "<team-policy>" not in "\n".join(second)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_framework_leader_policy_rides_the_attachment_lane(self):
        """With the production attachment manager the policy is in the registered snapshot."""
        backend = _FakeTeamBackend(team=_StubTeam("Beta", "Generic team"), self_member_name="leader1")
        builder = SystemPromptBuilder(language="cn")
        agent = _AttachmentStubAgent(builder)
        rail = _leader_rail(backend, dispatch_mode="scheduled", bootstrap_mode="framework")
        rail.init(agent)
        ctx = _StubContext()
        batch = ["ship it"]
        ctx.inputs = UserMessageInputs(parts=batch, source="query")

        await rail.on_user_message(ctx)
        snapshot = await _sync_attachments(agent, ctx)

        assert batch[-1] == "ship it"
        assert "<team-policy>" not in "\n".join(batch)
        assert snapshot is not None
        assert "<team-policy>" in snapshot.content
        assert "<team-context>" in snapshot.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_leader_bootstrap_mode_delivers_no_policy_block(self):
        """The default lane is untouched: policy comes from build_team, not the tracker."""
        backend = _FakeTeamBackend(team=_StubTeam("Beta", "Test team"), self_member_name="leader1")
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = _leader_rail(backend, dispatch_mode="scheduled")
        rail.init(agent)
        ctx = _StubContext()
        batch = ["go"]
        ctx.inputs = UserMessageInputs(parts=batch, source="query")

        await rail.on_user_message(ctx)
        await rail.before_model_call(ctx)

        assert "<team-policy>" not in "\n".join(batch)
        assert TeamSectionName.BOOTSTRAP in builder.get_all_sections()

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_teammate_never_gets_a_policy_block(self):
        backend = _FakeTeamBackend(team=_StubTeam("Beta", "Test team"), self_member_name="dev1")
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = TeamPolicyRail(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            dispatch_mode="scheduled",
            bootstrap_mode="framework",
            team_backend=backend,
        )
        rail.init(agent)
        ctx = _StubContext()
        batch = ["hello"]
        ctx.inputs = UserMessageInputs(parts=batch, source="query")

        await rail.on_user_message(ctx)

        assert "<team-policy>" not in "\n".join(batch)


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
        snapshot = await _sync_attachments(agent, ctx)
        user_message = UserMessage(content="\n".join(batch))
        await ctx.context.add_messages(user_message)

        assert [part for part in batch if not _CLOCK_PATTERN.fullmatch(part)] == ["ship it"]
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
        delta = await _sync_attachments(agent, ctx)

        assert isinstance(delta, UserMessage)
        assert ctx.context.messages[-2].role == "tool"
        assert ctx.context.messages[-1] == delta
        assert "<prompt-attachment" not in delta.content
        assert delta.content.startswith("<system-reminder>\n")
        assert delta.content.endswith("\n</system-reminder>")
        assert "动态上下文已经变化" in delta.content
        assert '<team-event kind="roster-change">' in delta.content
        assert "[加入] member_name=dev2" in delta.content
        assert "member_name: leader1" not in delta.content
        assert "不再生效" not in delta.content
        assert snapshot.content == snapshot_content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_rebuilt_agent_keeps_team_context_active(self):
        """A rebuilt member starts with an empty attachment registry.

        The persisted conversation still records ``team.context`` as active, so
        the rebuilt rail must register it again; otherwise the next sync would
        tell the member its own identity and team are no longer in effect.
        """
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        session = _StubSession()
        ctx = _StubContext(session=session)

        first_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        first_rail = _leader_rail(backend)
        first_rail.init(first_agent)
        ctx.inputs = UserMessageInputs(parts=["go"], source="query")
        await first_rail.on_user_message(ctx)
        snapshot = await _sync_attachments(first_agent, ctx)
        await ctx.context.add_messages(UserMessage(content="go"))
        assert snapshot is not None
        assert "<team-context>" in snapshot.content

        # Next round: new agent instance, fresh manager, same session + history.
        rebuilt_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        rebuilt_rail = _leader_rail(backend)
        rebuilt_rail.init(rebuilt_agent)
        ctx.inputs = UserMessageInputs(parts=["hello again"], source="query")
        await rebuilt_rail.on_user_message(ctx)
        await rebuilt_rail.before_model_call(ctx)
        second = await _sync_attachments(rebuilt_agent, ctx)

        assert second is None
        assert "不再生效" not in _team_texts(ctx)
        logger.info("Rebuilt agent re-registered team.context without a removal delta")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_history_with_withdrawn_team_context_is_restored(self):
        """Sessions already hit by the withdrawal get the state back next round."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        ctx = _StubContext()
        first_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        first_rail = _leader_rail(backend)
        first_rail.init(first_agent)
        await first_rail.before_model_call(ctx)
        await _sync_attachments(first_agent, ctx)
        # Reproduce the old behaviour: the section vanished from the registry.
        await first_agent.prompt_attachment_manager.clear_section(session_id=_SESSION_ID, section="team.context")
        await first_agent.prompt_attachment_manager.add_section(
            session_id=_SESSION_ID,
            section="runtime.setting",
            content="runtime",
            kind="runtime",
            source="test",
        )
        withdrawn = await _sync_attachments(first_agent, ctx)
        assert withdrawn is not None
        assert "不再生效" in withdrawn.content

        rebuilt_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        rebuilt_rail = _leader_rail(backend)
        rebuilt_rail.init(rebuilt_agent)
        await rebuilt_agent.prompt_attachment_manager.add_section(
            session_id=_SESSION_ID,
            section="runtime.setting",
            content="runtime",
            kind="runtime",
            source="test",
        )
        await rebuilt_rail.before_model_call(ctx)
        restored = await _sync_attachments(rebuilt_agent, ctx)

        assert restored is not None
        assert "<team-context>" in restored.content
        assert "member_name: leader1" in restored.content
        assert "不再生效" not in restored.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_roster_change_after_rebuild_stays_a_delta(self):
        """Re-registering across a rebuild must not turn later changes into snapshots."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        session = _StubSession()
        ctx = _StubContext(session=session)

        first_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        first_rail = _leader_rail(backend)
        first_rail.init(first_agent)
        await first_rail.before_model_call(ctx)
        await _sync_attachments(first_agent, ctx)

        rebuilt_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        rebuilt_rail = _leader_rail(backend)
        rebuilt_rail.init(rebuilt_agent)
        await rebuilt_rail.before_model_call(ctx)
        assert await _sync_attachments(rebuilt_agent, ctx) is None

        backend.add_member(_StubMember("dev2", "Newbie"), mtime=2)
        await rebuilt_rail.before_model_call(ctx)
        delta = await _sync_attachments(rebuilt_agent, ctx)
        assert delta is not None
        assert '<team-event kind="roster-change">' in delta.content
        assert "[加入] member_name=dev2" in delta.content
        assert "<team-context>" not in delta.content
        assert "不再生效" not in delta.content

        # Another rebuild re-registers the delta it last delivered: still quiet.
        again_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        again_rail = _leader_rail(backend)
        again_rail.init(again_agent)
        await again_rail.before_model_call(ctx)
        assert await _sync_attachments(again_agent, ctx) is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_lost_history_snapshot_restores_full_state(self):
        """Without a snapshot in history the whole state is registered, not the last delta."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev")],
            self_member_name="leader1",
        )
        session = _StubSession()
        ctx = _StubContext(session=session)
        agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        rail = _leader_rail(backend)
        rail.init(agent)
        await rail.before_model_call(ctx)
        await _sync_attachments(agent, ctx)
        backend.add_member(_StubMember("dev2", "Newbie"), mtime=2)
        await rail.before_model_call(ctx)
        await _sync_attachments(agent, ctx)

        # Compaction dropped every attachment message; the member is rebuilt.
        compacted = _StubContext(session=session)
        rebuilt_agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
        rebuilt_rail = _leader_rail(backend)
        rebuilt_rail.init(rebuilt_agent)
        await rebuilt_rail.before_model_call(compacted)
        snapshot = await _sync_attachments(rebuilt_agent, compacted)

        assert snapshot is not None
        assert "<team-context>" in snapshot.content
        assert "member_name: leader1" in snapshot.content
        assert '<team-event kind="roster">' in snapshot.content
        assert "member_name=dev2" in snapshot.content
        assert "roster-change" not in snapshot.content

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
        assert _without_clock(second.content) == "[STEERING] task board"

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
        assert _without_clock(query.content) == "build me a team"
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
        assert _without_clock(ctx.context.messages[0].content) == "build me a team"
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
            team_workspace_path="/abs/team-workspace",
            team_outputs_dir="/abs/team-workspace/artifacts/2026-09-01/chat-1/outputs",
        )
        rail.init(agent)

        ctx = _StubContext()
        query = await _admit(rail, ctx, "build me a team")
        assert _without_clock(query.content) == "build me a team"

        backend.set_team(_StubTeam("Beta", "报数小队", "count off"), mtime=7)
        backend.register_self(_StubMember("leader1", "队长"), mtime=7)
        second = await _admit(rail, ctx, "go")

        assert second.count("<team-context>") == 1 if isinstance(second, str) else True
        assert second.content.count("<team-context>") == 1
        assert "# 团队信息" in second.content
        assert "/abs/team-workspace/artifacts/2026-09-01/chat-1/outputs" in second.content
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
        assert _without_clock(second.content) == "still going"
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
        assert _without_clock(second.content) == "second round"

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
            team_workspace_path="/abs/team-workspace",
            team_outputs_dir="/abs/team-workspace/artifacts/2026-09-01/chat-1/outputs",
        )
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))

        ctx = _StubContext()
        first = await _admit(rail, ctx, "go")
        assert "/abs/team-workspace/artifacts/2026-09-01/chat-1/outputs" in first.content
        assert "/abs/team-workspace" in first.content

        # A renamed team is announced again rather than rewritten in place.
        backend.set_team(_StubTeam("Beta-renamed", "Test"), mtime=99)
        second = await _admit(rail, ctx, "next")
        assert "Beta-renamed" in second.content
        assert "/abs/team-workspace/artifacts/2026-09-01/chat-1/outputs" in second.content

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
        rail = _leader_rail(backend, base_prompt="Stay sharp")
        rail.init(agent)
        await rail.before_model_call(_StubContext())

        # The leader's prefix is bootstrap-then-extra; the priority ordering
        # that used to be visible across role/workflow/lifecycle now belongs to
        # the disclosure (asserted below).
        prompt = builder.build()
        assert prompt.index("TeamLeader") < prompt.index("Stay sharp")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_disclosure_keeps_the_section_ordering(self):
        # The build_team result reuses the same priority-ordered assembly the
        # system prompt used to have, so the leader reads them in one order.
        policy = build_leader_policy_disclosure(language="cn")
        idx_role = policy.index("# 团队角色")
        idx_workflow = policy.index("# 工作流程")
        idx_lifecycle = policy.index("# 团队生命周期")
        idx_dispatch = policy.index("# 任务下发与获取")
        assert idx_role < idx_workflow < idx_lifecycle < idx_dispatch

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
        rail = _leader_rail(backend, base_prompt="Stay sharp")
        rail.init(agent)
        await rail.before_model_call(_StubContext())
        assert builder.has_section(TeamSectionName.BOOTSTRAP)

        rail.uninit(agent)
        for name in (TeamSectionName.BOOTSTRAP, TeamSectionName.EXTRA):
            assert not builder.has_section(name)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_fork_off_keeps_identity_output_byte_identical(self):
        """enable_fork=False must not change the identity render path at all."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev", "Coder")],
            self_member_name="leader1",
        )
        # Pre-fork reference: same member, fork capability off by default.
        rail = _leader_rail(backend)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        ctx = _StubContext()
        message = await _admit(rail, ctx, "work")
        assert "<team-context>" in message.content
        assert "<identity>" not in message.content
        assert "身份转换能力" not in message.content
        assert "你的 member_name: leader1" in message.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_fork_on_wraps_identity_and_skips_conversion_for_plain_spawn(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev", "Coder")],
            self_member_name="leader1",
        )
        backend.set_fork_enabled(True)
        rail = _leader_rail(backend, fork_source=None)
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        ctx = _StubContext()
        message = await _admit(rail, ctx, "work")
        assert "<team-context>" in message.content
        assert "<identity>" in message.content
        assert "身份转换能力" in message.content
        # Plain spawn (no fork_source): capability statement present, but no
        # conversion notice.
        assert "<identity-conversion>" not in message.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_fork_source_renders_conversion_notice_in_identity(self):
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev", "Coder")],
            self_member_name="leader1",
        )
        backend.set_fork_enabled(True)
        rail = _leader_rail(backend, fork_source="reader")
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        ctx = _StubContext()
        message = await _admit(rail, ctx, "work")
        assert "<identity-conversion>" in message.content
        assert "reader" in message.content
        assert "不再适用" in message.content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_fork_on_team_info_only_update_renders_no_empty_identity(self):
        """A team-info change after identity was emitted must not create an
        empty <identity> block (or a duplicated conversion notice)."""
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test team"),
            members=[_StubMember("dev1", "Dev", "Coder")],
            self_member_name="leader1",
        )
        backend.set_fork_enabled(True)
        rail = _leader_rail(backend, fork_source="reader")
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        ctx = _StubContext()

        first = await _admit(rail, ctx, "work")
        assert "<identity>" in first.content
        assert "<identity-conversion>" in first.content

        # Identity is already emitted; only the team row changes.
        backend.set_team(_StubTeam("Beta-renamed", "Test"), mtime=99)
        second = await _admit(rail, ctx, "next")
        assert "Beta-renamed" in second.content
        assert "<identity>" not in second.content
        assert "<identity-conversion>" not in second.content



class TestTeamPolicyRailHitt:
    """HITT contract is a static builder section gated on ``hitt_enabled``; the
    human roster is folded into the roster message as a ``[human]`` tag.

    The tag is gated on the viewer: LEADER / HUMAN_AGENT always, TEAMMATE only
    when ``expose_human_agents_to_teammates`` is set (F_18 privacy default).
    """

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_contract_disclosed_to_leader_and_human_tagged_in_roster(self):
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

        # F_76: the leader's HITT contract rides the build_team disclosure —
        # that call is also what settles the effective enable_hitt value, so
        # the contract and the capability now appear together.
        assert not builder.has_section(TeamSectionName.HITT)
        disclosure = build_leader_policy_disclosure(language="cn", hitt_enabled=True)
        assert "禁止" in disclosure
        assert disclosure != build_leader_policy_disclosure(language="cn", hitt_enabled=False)
        # The roster message is the state lane and is unaffected.
        body = message.content
        assert "member_name=alice" in body
        assert "[human]" in body
        logger.info("HITT contract disclosed via build_team; human tagged in the roster message")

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
        # A teammate still carries the contract in its prefix — its conventions
        # are fixed at spawn and it has no build_team call to disclose them.
        backend = _FakeTeamBackend(
            team=_StubTeam("Beta", "Test"),
            members=[],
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
            assert "<team-clock" in content

    @pytest.mark.level1
    def test_external_cli_prompt_has_inbound_tags(self):
        prompt = build_team_member_system_prompt(role=TeamRole.LEADER, member_name="l", language="cn")
        assert "team-inbound" in prompt
        assert "prompt-attachment" not in prompt

    @pytest.mark.level1
    def test_external_cli_prompt_includes_task_dispatch_section(self):
        # EXTERNAL_CLI shares the teammate dispatch template (claim/complete);
        # _DISPATCH_ROLE_SLUGS must list it or the section vanishes and the
        # member loses its task-intake instructions.
        prompt = build_team_member_system_prompt(role=TeamRole.EXTERNAL_CLI, member_name="cli-1", language="cn")
        assert "# 任务下发与获取" in prompt

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_rail_static_sections_include_the_notice(self):
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = TeamPolicyRail(role=TeamRole.TEAMMATE, member_name="dev1", language="cn")
        rail.init(agent)
        await rail.before_model_call(_StubContext())
        assert TeamSectionName.INBOUND_TAGS in builder.get_all_sections()

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_leader_reads_the_notice_from_the_disclosure(self):
        # The leader gets the same notice, just later: the tags only start
        # appearing in its inputs once the team exists.
        builder = SystemPromptBuilder(language="cn")
        agent = _StubAgent(builder)
        rail = TeamPolicyRail(role=TeamRole.LEADER, member_name="l", language="cn")
        rail.init(agent)
        await rail.before_model_call(_StubContext())
        assert TeamSectionName.INBOUND_TAGS not in builder.get_all_sections()
        assert "team-inbound" in build_leader_policy_disclosure(language="cn")


class TestMemberStateStaysOutOfTheSystemPrompt:
    """Who a member is never reaches any system prompt.

    The member's name and its private working agreement differ between members
    and can be evolved mid-session, so every member -- in-process or external
    CLI -- is told through ``<team-context>`` in its conversation. That keeps
    one cacheable prefix per role and one channel that can correct itself.
    """

    @pytest.mark.level1
    def test_static_sections_omit_member_state(self):
        secs = build_team_static_sections(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            language="cn",
        )
        rendered = "\n".join(str(s.content) for s in secs)
        assert "你的 member_name" not in rendered

    @pytest.mark.level1
    def test_external_cli_prompt_omits_member_state(self):
        prompt = build_team_member_system_prompt(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            language="cn",
            workspace_prompt_variant="external",
        )
        # The standing policy is there; who the member is is not.
        assert "团队角色" in prompt
        assert "你的 member_name" not in prompt
        assert "ship small PRs" not in prompt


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


# ---------------------------------------------------------------------------
# Steering batch quota (F_78)
# ---------------------------------------------------------------------------


class _StubDrainContext:
    """AgentCallbackContext stand-in carrying only the drain inputs."""

    def __init__(self, pending: int = 0) -> None:
        self.inputs = SteeringDrainInputs(pending=pending)


async def _quota(rail: TeamPolicyRail, pending: int = 5) -> int | None:
    """Ask the rail how much of a backlog of ``pending`` this drain may take."""
    ctx = _StubDrainContext(pending=pending)
    await rail.before_steering_drain(ctx)
    return ctx.inputs.limit


class TestTeamPolicyRailSteeringQuota:
    """Non-leader members take the backlog in bounded batches; the leader does not."""

    @staticmethod
    def _rail(role: TeamRole, steer_batch_size: int = 2) -> TeamPolicyRail:
        """Build a rail in the given team role."""
        return TeamPolicyRail(
            role=role,
            member_name="dev1",
            language="cn",
            steer_batch_size=steer_batch_size,
        )

    @pytest.mark.asyncio
    @pytest.mark.level0
    @pytest.mark.parametrize(
        "role",
        [TeamRole.TEAMMATE, TeamRole.HUMAN_AGENT, TeamRole.BRIDGE_AGENT, TeamRole.WORKER],
    )
    async def test_non_leader_roles_cap_the_batch(self, role: TeamRole):
        """Every role that reads a mailbox gets the same cap — one gate, not four."""
        assert await _quota(self._rail(role)) == 2

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_leader_takes_the_whole_backlog(self):
        """It reads the sequence of boards, so it must keep seeing all of it."""
        assert await _quota(self._rail(TeamRole.LEADER)) is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_quota_follows_the_configured_batch_size(self):
        assert await _quota(self._rail(TeamRole.TEAMMATE, steer_batch_size=4)) == 4

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_quota_is_the_same_whatever_is_queued(self):
        """A fixed cap, not a fraction of the backlog: batches stay a known size."""
        rail = self._rail(TeamRole.TEAMMATE)
        assert [await _quota(rail, pending=depth) for depth in (1, 3, 50)] == [2, 2, 2]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_missing_inputs_are_tolerated(self):
        """Same defensive read as ``on_user_message``: no inputs, nothing to cap."""
        rail = self._rail(TeamRole.TEAMMATE)
        ctx = _StubDrainContext()
        ctx.inputs = None

        await rail.before_steering_drain(ctx)

        assert ctx.inputs is None


# ---------------------------------------------------------------------------
# F_119: review passes ride the member's next input under scheduled dispatch
# ---------------------------------------------------------------------------


class _OutcomeTaskManager:
    """Answers the outcome tracker's board query with fixed completed rows."""

    def __init__(self, completed: list, edited: list | None = None) -> None:
        self.completed = completed
        self.edited = edited or []

    async def get_tasks_by_assignee(self, member_name: str, status: str | None = None) -> list:
        return list(self.completed)

    async def unseen_edits(self, member_name: str) -> list:
        return list(self.edited)


def _verified_task(task_id: str):
    from types import SimpleNamespace

    return SimpleNamespace(task_id=task_id, title=f"title-{task_id}", reviewers=lambda: ["v1"])


def _teammate_rail(
    dispatch_mode: str,
    *,
    role: TeamRole = TeamRole.TEAMMATE,
) -> tuple[TeamPolicyRail, _FakeTeamBackend]:
    from openjiuwen.agent_teams.team_context import build_task_event_tracker

    backend = _FakeTeamBackend(self_member_name="dev1")
    backend.task_manager = _OutcomeTaskManager([_verified_task("done-1")])
    rail = TeamPolicyRail(
        role=role,
        member_name="dev1",
        language="cn",
        dispatch_mode=dispatch_mode,
        team_backend=backend,
        # What the configurator injects: the member's own tracker.
        task_event_tracker=build_task_event_tracker(dispatch_mode, team_backend=backend, member_name="dev1"),
    )
    return rail, backend


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_review_pass_rides_the_next_input_once():
    rail, _backend = _teammate_rail("scheduled")
    rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
    ctx = _StubContext()

    first = await _admit(rail, ctx, "next task")
    second = await _admit(rail, ctx, "another")

    assert '<team-event kind="task-verified">' in first.content
    assert "done-1" in first.content
    assert first.content.endswith("next task")
    assert "task-verified" not in second.content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_review_pass_stays_inline_with_the_attachment_manager():
    """The notice is an event: it joins the input, never the team.context attachment."""
    rail, _backend = _teammate_rail("scheduled")
    agent = _AttachmentStubAgent(SystemPromptBuilder(language="cn"))
    rail.init(agent)
    ctx = _StubContext()
    batch = ["next task"]
    ctx.inputs = UserMessageInputs(parts=batch, source="query")

    await rail.on_user_message(ctx)
    attachment = await _sync_attachments(agent, ctx)

    assert '<team-event kind="task-verified">' in batch[0]
    assert batch[-1] == "next task"
    assert attachment is not None
    assert "task-verified" not in attachment.content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_autonomous_and_leader_rails_carry_no_outcome_notice():
    autonomous, _ = _teammate_rail("autonomous")
    autonomous.init(_StubAgent(SystemPromptBuilder(language="cn")))
    leader, _ = _teammate_rail("scheduled", role=TeamRole.LEADER)
    leader.init(_StubAgent(SystemPromptBuilder(language="cn")))

    autonomous_msg = await _admit(autonomous, _StubContext(), "go")
    leader_msg = await _admit(leader, _StubContext(), "go")

    assert "task-verified" not in autonomous_msg.content
    assert "task-verified" not in leader_msg.content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_rail_borrows_the_members_tracker_so_an_edit_is_told_once():
    """F_129: the rail and the edit event share the TeamAgent-owned tracker."""
    from types import SimpleNamespace

    from openjiuwen.agent_teams.team_context import TASK_REVISION_STATE_KEY, TaskRevisionTracker

    edited = SimpleNamespace(
        task_id="t1",
        title="build",
        revision=1,
        observed_revision=0,
        change_notes='[{"revision": 1, "note": "tightened criteria", "by": "leader"}]',
    )
    backend = _FakeTeamBackend(self_member_name="dev1")
    backend.task_manager = _OutcomeTaskManager([], edited=[edited])
    shared = TaskRevisionTracker(team_backend=backend, member_name="dev1")

    def _rail() -> TeamPolicyRail:
        rail = TeamPolicyRail(
            role=TeamRole.TEAMMATE,
            member_name="dev1",
            language="cn",
            dispatch_mode="autonomous",
            team_backend=backend,
            task_event_tracker=shared,
        )
        rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
        return rail

    ctx = _StubContext()
    first = await _admit(_rail(), ctx, "a mail")
    # A rebuilt rail borrows the same tracker: nothing left to tell.
    second = await _admit(_rail(), ctx, "another mail")

    assert '<team-event kind="task-revised">' in first.content and "tightened criteria" in first.content
    assert "task-revised" not in second.content
    assert ctx.session.get_state(TASK_REVISION_STATE_KEY) == ["t1@1"]

    edited.revision = 2
    assert (await shared.claim(ctx.session)) is not None  # the edit event's path claims r2 first
    third = await _admit(_rail(), ctx, "a third mail")
    assert "task-revised" not in third.content
    await shared.persist(ctx.session)  # the claiming path persists its own claim
    assert ctx.session.get_state(TASK_REVISION_STATE_KEY) == ["t1@2"]



@pytest.mark.asyncio
@pytest.mark.level0
async def test_every_admitted_input_carries_one_clock_anchor():
    """Each admitted input is stamped with the current time, steering included.

    Inbound messages carry absolute send times only, so the anchor is the one
    place a member learns what "now" is. It sits right in front of the inputs
    it stamps; team state folded into the same input still goes first.
    """
    backend = _FakeTeamBackend(
        team=_StubTeam("Beta", "Test"),
        members=[_StubMember("dev1", "Dev")],
        self_member_name="leader1",
    )
    rail = _leader_rail(backend)
    rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
    ctx = _StubContext()

    first = await _admit(rail, ctx, "<team-inbound>hello</team-inbound>")
    second = await _admit(rail, ctx, "task board", source="steering", prefix="[STEERING] ")

    for message in (first, second):
        assert len(_CLOCK_PATTERN.findall(message.content)) == 1
    clock_at = _CLOCK_PATTERN.search(first.content).start()
    assert first.content.index("<team-context>") < clock_at < first.content.index("<team-inbound>")
    assert second.content.startswith("[STEERING] <team-clock ")
    assert second.content.endswith("task board")


@pytest.mark.asyncio
@pytest.mark.level1
async def test_clock_anchor_follows_superseded_board_pruning():
    """Pruning runs on the original inputs; the anchor is added to what survives."""
    rail, _backend = _teammate_rail("autonomous")
    rail.init(_StubAgent(SystemPromptBuilder(language="cn")))
    old_board = render_event(kind="task-board", body="old")
    new_board = render_event(kind="task-board", body="new")
    ctx = _StubContext()
    batch = [old_board, new_board]
    ctx.inputs = UserMessageInputs(parts=batch, source="query")

    await rail.on_user_message(ctx)

    assert old_board not in batch
    assert batch[-1] == new_board
    assert sum(1 for part in batch if _CLOCK_PATTERN.fullmatch(part)) == 1


@pytest.mark.level1
def test_policy_rail_takes_the_bound_group_only_with_the_expert_catalog():
    from types import SimpleNamespace

    from openjiuwen.agent_teams.rails.elements import _expert_scope_group
    from openjiuwen.agent_teams.rails.team_context import ExpertBinding, TeamHandleKey

    binding = ExpertBinding(bound_group=BoundAgentGroup(name="designer"))
    with_catalog = SimpleNamespace(
        extras={TeamHandleKey.EXPERT_CATALOG: object(), TeamHandleKey.EXPERT_BINDING: binding},
    )
    without_catalog = SimpleNamespace(extras={TeamHandleKey.EXPERT_BINDING: binding})

    assert _expert_scope_group(with_catalog) == "designer"
    assert _expert_scope_group(without_catalog) is None, "the section names expert tools that are not wired"


@pytest.mark.level1
def test_policy_rail_factory_borrows_the_injected_task_tracker():
    """The configurator-owned tracker rides extras; each rebuilt rail borrows it (F_129)."""
    from types import SimpleNamespace

    from openjiuwen.agent_teams.rails.elements import build_team_policy_rail
    from openjiuwen.agent_teams.rails.team_context import inject_team_handles
    from openjiuwen.agent_teams.team_context import TaskRevisionTracker

    backend = _FakeTeamBackend(self_member_name="dev1")
    backend.workspace_cache = None
    shared = TaskRevisionTracker(team_backend=backend, member_name="dev1")
    context = SimpleNamespace(role="teammate", member_name="dev1", language="cn", extras={})
    inject_team_handles(context.extras, team_backend=backend, task_event_tracker=shared)

    first = build_team_policy_rail({"dispatch_mode": "autonomous"}, context)
    second = build_team_policy_rail({"dispatch_mode": "autonomous"}, context)

    assert first is not second
    assert first._outcome_tracker is shared and second._outcome_tracker is shared


@pytest.mark.level1
def test_a_teammate_rail_without_an_injected_tracker_announces_nothing():
    """No rail-owned fallback: a second tracker would repeat what the runtime announced."""
    backend = _FakeTeamBackend(self_member_name="dev1")
    rail = TeamPolicyRail(
        role=TeamRole.TEAMMATE,
        member_name="dev1",
        language="cn",
        dispatch_mode="autonomous",
        team_backend=backend,
    )

    assert rail._outcome_tracker is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_the_inner_agent_gets_the_very_session_the_native_holds():
    """The rail and the TeamHarness share one baseline only if both see one session object (F_129)."""
    from openjiuwen.core.session.agent import create_agent_session
    from openjiuwen.core.single_agent import AgentCard
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.schema.config import DeepAgentConfig
    from tests.unit_tests.harness.test_deep_agent import FakeReactAgent

    agent = DeepAgent(AgentCard(name="deep", description="t")).configure(
        DeepAgentConfig(enable_task_loop=False, language="cn")
    )
    fake = FakeReactAgent()
    agent.set_react_agent(fake, initialized=True)
    session = create_agent_session(card=agent.card)

    await agent.invoke("hello", session)

    assert fake.invoke_calls[0]["session"] is session


@pytest.mark.level0
@pytest.mark.parametrize("language", ["cn", "en"])
def test_scheduled_leader_policy_drops_every_reviewer_passage_when_verification_is_off(language: str):
    """Task verification off: the disclosure says nothing about a gate the tools drop."""
    on = build_leader_policy_disclosure(dispatch_mode="scheduled", language=language, task_verification=True)
    off = build_leader_policy_disclosure(dispatch_mode="scheduled", language=language, task_verification=False)

    assert "reviewer" in on and "in_review" in on
    for marker in ("reviewer", "in_review", "max_review_rounds", "enable_task_verification", "{{"):
        assert marker not in off, marker
    # The rest of the scheduled conventions are untouched.
    assert "depends_on" in off and "approve_plan" in off


@pytest.mark.level1
def test_verification_flag_leaves_autonomous_policy_unchanged():
    """Autonomous dispatch has no verify gate to drop, so the flag changes nothing."""
    assert build_leader_policy_disclosure(language="cn", task_verification=False) == build_leader_policy_disclosure(
        language="cn", task_verification=True
    )


_VERIFY_MARKERS = ("reviewer", "in_review", "verify_task", "验证者", "验收（")


@pytest.mark.level0
@pytest.mark.parametrize("language", ["cn", "en"])
@pytest.mark.parametrize("dispatch_mode", ["autonomous", "scheduled"])
@pytest.mark.parametrize("variant", ["native", "external"])
def test_member_prompt_drops_the_verify_gate_when_verification_is_off(language: str, dispatch_mode: str, variant: str):
    """A member of a team without task verification reads nothing about reviewing."""
    def render(task_verification: bool) -> str:
        return build_team_member_system_prompt(
            role=TeamRole.TEAMMATE,
            member_name="dev-1",
            dispatch_mode=dispatch_mode,
            language=language,
            workspace_prompt_variant=variant,
            task_verification=task_verification,
        )

    on, off = render(True), render(False)
    assert "in_review" in on and "verify_task" in on
    for marker in _VERIFY_MARKERS:
        assert marker not in off, marker
    assert "{{" not in off
    assert "completed" in off and "planning" in off


@pytest.mark.level1
@pytest.mark.parametrize("language", ["cn", "en"])
def test_human_agent_prompt_drops_the_reviewer_duty_when_verification_is_off(language: str):
    """The avatar's reviewer paragraph follows the same flag."""
    def render(task_verification: bool) -> str:
        return build_team_member_system_prompt(
            role=TeamRole.HUMAN_AGENT,
            member_name="human-1",
            language=language,
            hitt_enabled=True,
            task_verification=task_verification,
        )

    assert "verify_task" in render(True)
    off = render(False)
    assert "verify_task" not in off and "in_review" not in off and "{{" not in off
