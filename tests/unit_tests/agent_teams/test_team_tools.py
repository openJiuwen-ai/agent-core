# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for team_tools module"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.context import (
    reset_session_id,
    set_session_id,
)
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import TeamEvent
from openjiuwen.agent_teams.schema.status import (
    ExecutionStatus,
    MemberMode,
    MemberStatus,
    TaskStatus,
)
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    TeamDatabase,
)
from openjiuwen.agent_teams.tools.locales import Translator, make_translator
from openjiuwen.agent_teams.schema.team import (
    ExternalCliAgentSpec,
    MemberOpResult,
    TeamMemberSpec,
    TeamRole,
)
from openjiuwen.agent_teams.tools.team import MemberReconcileReport, TeamBackend
from openjiuwen.agent_teams.tools.team_tools import (
    ApprovePlanTool,
    ApproveToolCallTool,
    BuildTeamTool,
    ClaimTaskTool,
    CleanTeamTool,
    ListMembersTool,
    MappedToolOutput,
    SendMessageTool,
    ShutdownMemberTool,
    SpawnExternalCliTool,
    SpawnHumanAgentTool,
    SpawnTeammateTool,
    TaskCreateTool,
    UpdateTaskTool,
    ViewTaskToolV2,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.tools.base_tool import ToolOutput


@pytest.fixture
def t() -> Translator:
    """Provide a default (cn) translator for tool construction."""
    return make_translator("cn")


@pytest.fixture
def db_config():
    """Provide in-memory database config for testing"""
    return DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")


@pytest_asyncio.fixture
async def db(db_config):
    """Provide initialized database instance"""
    token = set_session_id("session_id")
    database = TeamDatabase(db_config)
    try:
        await database.initialize()
        yield database
    finally:
        reset_session_id(token)
        await database.close()


@pytest_asyncio.fixture
async def message_bus():
    """Provide Messager mock instance for testing"""
    bus = AsyncMock(spec=Messager)
    yield bus


@pytest_asyncio.fixture
async def agent_team(db, message_bus):
    """Provide initialized AgentTeam instance with pre-created team"""
    team_id = "test_team"
    await db.team.create_team(team_name=team_id, display_name="Test Team", leader_member_name="leader1")
    return TeamBackend(
        team_name=team_id,
        member_name="leader1",
        is_leader=True,
        db=db,
        messager=message_bus,
    )


@pytest_asyncio.fixture
async def agent_team_without_team(db, message_bus):
    """Provide AgentTeam instance without pre-created team (for BuildTeamTool tests)"""
    return TeamBackend(
        team_name="test_team",
        member_name="leader1",
        is_leader=True,
        db=db,
        messager=message_bus,
    )


@pytest.fixture
def sample_agent_card():
    """Provide sample AgentCard for testing"""
    return AgentCard(name="TestAgent", description="A test agent", version="1.0.0")


def _patch_create_team_boom(backend, monkeypatch, text="db gone"):
    """让 build_team 在 create_team 处确定性失败（RuntimeError 不经
    with_db_retry 重试，传播即时）。"""

    async def _create_boom(**kwargs):
        raise RuntimeError(text)

    monkeypatch.setattr(backend.db.team, "create_team", _create_boom)


# ========== Team Management Tools ==========


class TestBuildTeamTool:
    """Test BuildTeamTool"""

    @pytest.mark.level0
    def test_initialization(self, agent_team_without_team, t):
        """Test tool initialization"""
        tool = BuildTeamTool(agent_team_without_team, t)
        assert tool.card.name == "build_team"
        assert tool.card.id == "team.build_team"
        assert tool.team == agent_team_without_team
        assert tool.db == agent_team_without_team.db
        assert tool.messager == agent_team_without_team.messager

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_success(self, agent_team_without_team, t, db):
        """Test invoking build team tool successfully"""
        tool = BuildTeamTool(agent_team_without_team, t)
        result = await tool.invoke(
            {
                "display_name": "My Team",
                "team_desc": "Test team description",
                "leader_display_name": "Lead",
                "leader_desc": "Project manager",
            }
        )

        assert result.success is True
        assert result.error is None
        # Verify team was created in database
        team_info = await db.team.get_team("test_team")
        assert team_info.display_name == "My Team"
        assert team_info.desc == "Test team description"
        # Verify leader was registered as a member
        leader = await db.member.get_member("leader1", "test_team")
        assert leader is not None
        assert leader.display_name == "Lead"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_with_minimal_args(self, agent_team_without_team, t, db):
        """Test invoking build team tool with minimal arguments"""
        tool = BuildTeamTool(agent_team_without_team, t)
        result = await tool.invoke(
            {
                "display_name": "Minimal Team",
                "team_desc": "A minimal team",
                "leader_display_name": "Lead",
                "leader_desc": "PM",
            }
        )

        assert result.success is True
        team_info = await db.team.get_team("test_team")
        assert team_info.display_name == "Minimal Team"
        assert team_info.desc == "A minimal team"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_failure_fires_callback_and_returns_retry_once(self, db, message_bus, t, monkeypatch):
        """A failed build_team latches via the callback and returns a retry-once message.

        the tool boundary digests tool failures into LLM-facing tool
        messages, so the failure would otherwise be invisible outside the
        round. The callback must fire exactly once with the error text; the
        tool returns success=False (not raise) so the LLM-facing message is
        ours: the first failure invites exactly one retry.
        """
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)

        # 基础设施失败（DB 写炸）——配置类错误（enable_hitt 越限）已豁免
        # 熔断计数，不能再用它做确定性失败源。
        _patch_create_team_boom(backend, monkeypatch)
        result = await tool.invoke(
            {
                "display_name": "X",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )

        assert result.success is False
        assert result.error and "db gone" in result.error
        assert len(failures) == 1
        assert "db gone" in failures[0]
        assert backend.consecutive_build_failures == 1
        assert backend.build_circuit_open is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_failure_callback_error_does_not_mask_build_error(self, db, message_bus, t, monkeypatch):
        """A raising on_team_build_failed callback must not mask the build failure."""

        async def _boom(_: str) -> None:
            raise RuntimeError("callback exploded")

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_boom,
        )
        tool = BuildTeamTool(backend, t)

        _patch_create_team_boom(backend, monkeypatch)
        result = await tool.invoke(
            {
                "display_name": "X",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )

        assert result.success is False
        assert result.error and "callback exploded" not in result.error
        assert "db gone" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_failure_without_callback_still_reports(self, agent_team_without_team, t, monkeypatch):
        """No callback wired: failure still returns a clean failure (no-op notify)."""
        tool = BuildTeamTool(agent_team_without_team, t)
        _patch_create_team_boom(agent_team_without_team, monkeypatch)
        result = await tool.invoke(
            {
                "display_name": "X",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )
        assert result.success is False
        assert result.error and "db gone" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_unreadable_failure_state_brakes_without_circuit(
            self, db, message_bus, t, monkeypatch):
        """判定读本身失败（超时/锁）≠ 未建成：不计数失败熔断（避免假熔断），
        但也不许无限重试——独立的未知态streak连续 2 次后快速拒绝（零 DB
        访问），并把降级文案换成"已停止尝试"；首次中性失败明确"本轮不要
        重试 build_team"。"""
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)
        _patch_create_team_boom(backend, monkeypatch)

        async def _probe_read_boom(*args, **kwargs):
            raise TimeoutError("DbSessions.read() exceeded the 30s watchdog")

        monkeypatch.setattr(backend.db.team, "get_team", _probe_read_boom)

        bad_args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
        }

        first = await tool.invoke(bad_args)
        assert first.success is False
        assert first.error and "db gone" in first.error  # 携带原始失败原因
        assert "本轮不要重试 build_team" in first.error
        assert backend.consecutive_build_unknown == 1
        assert backend.build_state_unknown_exhausted is False
        # 首次未知态也必须置 round-end latch：本轮确实没有可用团队，
        # 若模型遵守"本轮不要重试"直接单人收尾，静默会伪装成正常完成
        # （单轮会话下永远无信号）。
        assert len(failures) == 1 and "db gone" in failures[0]

        second = await tool.invoke(bad_args)
        assert second.success is False
        assert "已暂停尝试 build_team" in second.error
        assert "冷却后允许再试一次" in second.error
        assert backend.build_state_unknown_exhausted is True
        # 每次未知态尝试都置 latch（幂等；收尾读取即清）
        assert len(failures) == 2 and "db gone" in failures[1]

        # 第三次（冷却未到）：快速拒绝——不得再打 DB（build_team / 判定读
        # 都不许被调），但同样要置 latch（拒绝轮不得被当成干净轮次）。
        async def _explode(**kwargs):  # pragma: no cover - must never run
            raise AssertionError("build_team called after unknown-state exhaust")

        backend.build_team = _explode  # type: ignore[method-assign]

        async def _probe_forbidden(*args, **kwargs):  # pragma: no cover
            raise AssertionError("probe called during fast-refuse")

        monkeypatch.setattr(backend.db.team, "get_team", _probe_forbidden)

        third = await tool.invoke(bad_args)
        assert third.success is False
        assert "已暂停尝试 build_team" in third.error
        assert len(failures) == 3  # 快速拒绝同样置 latch（每轮一次）

        # 未知态不是失败：失败熔断计数保持干净
        assert backend.consecutive_build_failures == 0
        assert backend.build_circuit_open is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_unknown_state_streak_resets_on_determinate_outcome(
            self, db, message_bus, t, monkeypatch):
        """未知态streak在任一确定结果（确定未建成/半建成/成功）后清零：
        一次读失败 + 一次确定未建成，再把判定读打回失败——不得直接达阈值。"""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
        )
        tool = BuildTeamTool(backend, t)
        _patch_create_team_boom(backend, monkeypatch)

        bad_args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
        }

        async def _probe_read_boom(*args, **kwargs):
            raise TimeoutError("watchdog")

        monkeypatch.setattr(backend.db.team, "get_team", _probe_read_boom)
        first = await tool.invoke(bad_args)
        assert first.success is False
        assert backend.consecutive_build_unknown == 1

        # 确定未建成（判定读恢复、行不存在）→ 失败计数 +1，未知态清零
        monkeypatch.setattr(
            backend.db.team, "get_team",
            AsyncMock(return_value=None),
        )
        second = await tool.invoke(bad_args)
        assert second.success is False
        assert backend.consecutive_build_unknown == 0
        assert backend.consecutive_build_failures == 1
        assert backend.build_state_unknown_exhausted is False

        # 再遇判定读失败：streak 从 1 重新计，不达阈值
        monkeypatch.setattr(backend.db.team, "get_team", _probe_read_boom)
        third = await tool.invoke(bad_args)
        assert third.success is False
        assert backend.consecutive_build_unknown == 1
        assert backend.build_state_unknown_exhausted is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_unknown_state_brake_recovers_after_cooldown(
            self, db, message_bus, t, monkeypatch):
        """冷却到点允许半开探测：确定结果清零恢复；再失败重新计冷却——
        两次瞬时读失败不得把 build_team 锁死到会话结束（此前快速拒绝
        封死全部清零入口，形成会话级永久禁用）。"""
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)
        _patch_create_team_boom(backend, monkeypatch)

        probe_calls = 0

        async def _probe_read_boom(*args, **kwargs):
            nonlocal probe_calls
            probe_calls += 1
            raise TimeoutError("watchdog")

        monkeypatch.setattr(backend.db.team, "get_team", _probe_read_boom)
        bad_args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
        }

        await tool.invoke(bad_args)  # unknown 1
        await tool.invoke(bad_args)  # unknown 2 → exhausted
        assert backend.build_state_unknown_exhausted is True

        # 冷却未到：快速拒绝，判定读不再执行
        before = probe_calls
        refused = await tool.invoke(bad_args)
        assert refused.success is False
        assert probe_calls == before

        # 冷却到点：放行一次半开探测（build_team 与判定读重新执行）
        original_cooldown = backend._build_unknown_cooldown_s  # type: ignore[attr-defined]
        backend._build_unknown_cooldown_s = 0.0  # type: ignore[attr-defined]
        half_open = await tool.invoke(bad_args)
        assert half_open.success is False
        assert probe_calls == before + 1
        assert backend.consecutive_build_unknown == 3
        assert backend.build_state_unknown_exhausted is True

        # 半开失败必须**重新武装**冷却：恢复正数冷却后，紧随的下一次
        # invoke 必须被快速拒绝且判定读不再执行（否则"只在首次耗尽写
        # 一次冷却起点"的实现会漏过——本用例是唯一的回归钉）。
        backend._build_unknown_cooldown_s = original_cooldown  # type: ignore[attr-defined]
        rearms = await tool.invoke(bad_args)
        assert rearms.success is False
        assert "已暂停尝试 build_team" in rearms.error
        assert probe_calls == before + 1  # 快速拒绝，判定读零调用

        # 判定读恢复且确定未建成：streak 清零、可重新尝试
        backend._build_unknown_cooldown_s = 0.0  # type: ignore[attr-defined]
        monkeypatch.setattr(backend.db.team, "get_team", AsyncMock(return_value=None))
        recovered = await tool.invoke(bad_args)
        assert recovered.success is False
        assert backend.consecutive_build_unknown == 0
        assert backend.build_state_unknown_exhausted is False
        assert backend.consecutive_build_failures == 1

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_circuit_opens_after_threshold_and_refuses_fast(self, db, message_bus, t, monkeypatch):
        """Second consecutive failure opens the circuit; later calls never reach
        build_team — and the fast refusal still latches a round-end failure
        signal (熔断后的轮次不得静默按"正常完成"收尾)."""
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)
        _patch_create_team_boom(backend, monkeypatch)
        bad_args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
        }

        first = await tool.invoke(bad_args)
        assert first.success is False
        assert backend.build_circuit_open is False

        second = await tool.invoke(bad_args)
        assert second.success is False
        assert backend.build_circuit_open is True
        assert backend.consecutive_build_failures == 2

        # Circuit open: fast refuse — build_team must not run at all.
        async def _explode(**kwargs):  # pragma: no cover - must never run
            raise AssertionError("build_team called while circuit open")

        backend.build_team = _explode  # type: ignore[method-assign]
        third = await tool.invoke(bad_args)
        assert third.success is False
        assert third.error and "db gone" in third.error  # carries the last failure reason
        # 第三次是熔断后的快速拒绝：同样置 latch（三轮检视对偶缺陷）
        assert len(failures) == 3

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_config_error_exempt_from_circuit_and_latch(self, db, message_bus, t, monkeypatch):
        """配置/参数类错误（能力天花板越限）不计熔断、不 latch：

        两次同类参数错不得开闸——LLM 修正参数后必须还能建团。
        """
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)
        bad_args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
            "enable_hitt": True,  # spec 天花板 False → AGENT_TEAM_CONFIG_INVALID
        }
        for _ in range(2):
            result = await tool.invoke(bad_args)
            assert result.success is False
            assert result.error and "enable_hitt" in result.error

        assert backend.consecutive_build_failures == 0
        assert backend.build_circuit_open is False
        assert failures == []

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_missing_required_arg_key_error_exempt_from_circuit(self, db, message_bus, t):
        """缺必需参数的 KeyError 在 try 之外抛出：

        参数缺失是 LLM 可修正的用法错误——不计熔断、不 latch，
        两次漏参不得开闸，否则熔断被毒化成永久且推出误导性降级告警。
        """
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)
        missing_desc_args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            # leader_desc 缺失
        }
        for _ in range(2):
            with pytest.raises(KeyError):
                await tool.invoke(missing_desc_args)

        assert backend.consecutive_build_failures == 0
        assert backend.build_circuit_open is False
        assert failures == []

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_partial_built_failure_does_not_count_circuit(self, db, message_bus, t):
        """create_team 落行后的失败（成员注册等）= 半建成，不计熔断，但仍要
        置 round-end latch（以当轮半建成原因）：文案已改为"初始化不完整、
        必要时单人兜底"，静默按正常完成收尾会与文案口径分叉。

        否则行已在 → 重试必撞「已存在」→ 两次即熔断，
        leader 被永久禁用团队能力，而团队实际可用（spawn_member 可补齐）。
        """
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)

        async def _spawn_boom(**kwargs):
            raise RuntimeError("spawn exploded")

        backend.spawn_member = _spawn_boom  # type: ignore[method-assign]
        args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
        }
        # 两次失败（第二次 create_team 撞行已存在）都不应计熔断，但都要 latch
        for _ in range(2):
            result = await tool.invoke(args)
            assert result.success is False
            # 两轮的 reason 不同（首轮 spawn 爆炸、次轮 create_team 撞
            # 「已存在」），以半建成文案标记断言
            assert result.error and "禁止再调用 build_team" in result.error
            # 结构化失败：自动补齐后的期望/当前人数必须出现在文案里
            assert "期望 1 个" in result.error
            assert "当前 0 个" in result.error
            # 文案不得再指引不存在的工具（预定义模式下无任何 spawn 工具，
            # list_members 也未注册给 leader）
            assert "spawn_member" not in result.error
            assert "list_members" not in result.error

        assert backend.consecutive_build_failures == 0
        assert backend.build_circuit_open is False
        # 半建成同样要收尾可见：两轮各置一次 latch，原因分别是首轮
        # 成员注册失败与次轮 create_team 撞「已存在」
        assert len(failures) == 2
        assert "spawn exploded" in failures[0]
        assert "Failed to create team" in failures[1]
        # 团队行确实已落库（半建成前提成立）
        assert await db.team.get_team("test_team") is not None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_partial_built_clears_stale_latch(self, db, message_bus, t):
        """半建成分支必须清掉前轮"未建成"遗留的 latch：

        先有一次未建成失败（latch 置位）→ 重试时 create_team 已把行写入
        但后续失败 → 半建成 → on_team_build_recovered 清掉前轮原因，随后
        notify_build_failed 换上本轮原因——收尾告警与"初始化未完整"文案
        一致，不会复用前轮"未建成"的旧原因。
        """
        events: list[str] = []

        async def _on_failed(error: str) -> None:
            events.append(f"failed:{error}")

        async def _on_recovered() -> None:
            events.append("recovered")

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
            on_team_build_recovered=_on_recovered,
        )
        tool = BuildTeamTool(backend, t)
        args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
        }

        # 第一次：未建成失败（create_team 即炸）→ latch 路径
        async def _create_boom(**kwargs):
            raise RuntimeError("db gone")

        real_create = backend.db.team.create_team
        backend.db.team.create_team = _create_boom  # type: ignore[method-assign]
        first = await tool.invoke(args)
        assert first.success is False
        assert events == ["failed:RuntimeError: db gone"]

        # 第二次：行落库后 spawn 失败 → 半建成 → 清 latch
        backend.db.team.create_team = real_create  # type: ignore[method-assign]

        async def _spawn_boom(**kwargs):
            raise RuntimeError("spawn exploded")

        backend.spawn_member = _spawn_boom  # type: ignore[method-assign]
        second = await tool.invoke(args)
        assert second.success is False
        assert second.error and "禁止再调用 build_team" in second.error
        assert "spawn_member" not in second.error
        assert "list_members" not in second.error
        # 先 recovered（清前轮原因）再 failed（置本轮半建成原因）
        assert events[1] == "recovered"
        assert events[2].startswith("failed:")
        assert "spawn exploded" in events[2]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_partial_build_reconcile_success_returns_team_usable(
            self, db, message_bus, t
    ):
        """行已落库、注册中断 → 补齐成功后工具按成功返回。

        预定义模式下 leader 工具集没有 list_members/spawn_member，恢复只能由
        运行时完成；补齐成功后团队立即可用，不再给模型一个不可执行的恢复序列。
        """
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
        )
        tool = BuildTeamTool(backend, t)

        async def _spawn_boom(**kwargs):
            raise RuntimeError("db read watchdog tripped")

        async def _fake_reconcile(*, team=None):
            return MemberReconcileReport(expected=2, present=2, created=["dev-1"])

        backend.spawn_member = _spawn_boom  # type: ignore[method-assign]
        backend.reconcile_predefined_members = _fake_reconcile  # type: ignore[method-assign]
        result = await tool.invoke(
            {
                "display_name": "X",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )

        assert result.success is True, result.error
        assert result.data["reconciled_members"] == ["dev-1"]
        assert result.data["recovered_from"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_partial_build_reconcile_timeout_reports_timeout(
            self, db, message_bus, t, monkeypatch
    ):
        """补齐超时要明确标注超时，而不是与异常共用"超时"文案。"""
        from openjiuwen.agent_teams.tools.locales import make_translator
        from openjiuwen.agent_teams.tools import tool_team as tool_team_mod

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
        )
        tool = BuildTeamTool(backend, make_translator("cn"))
        monkeypatch.setattr(tool_team_mod, "_BUILD_RECONCILE_TIMEOUT_SEC", 0.01)

        async def _spawn_boom(**kwargs):
            raise RuntimeError("db gone")

        async def _slow_reconcile(*, team=None):
            await asyncio.sleep(0.5)

        backend.spawn_member = _spawn_boom  # type: ignore[method-assign]
        backend.reconcile_predefined_members = _slow_reconcile  # type: ignore[method-assign]

        result = await tool.invoke(
            {
                "display_name": "X",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )

        assert result.success is False
        assert "自动补齐超时" in result.error
        assert "当前 ? 个" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_partial_build_reconcile_exception_reports_error(
            self, db, message_bus, t
    ):
        """补齐自身抛异常时文案必须报异常（不能误标为超时），且中英模板同源。"""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
        )
        tool = BuildTeamTool(backend, t)

        async def _spawn_boom(**kwargs):
            raise RuntimeError("db gone")

        async def _raise_reconcile(*, team=None):
            raise ValueError("reconciler exploded")

        backend.spawn_member = _spawn_boom  # type: ignore[method-assign]
        backend.reconcile_predefined_members = _raise_reconcile  # type: ignore[method-assign]

        result = await tool.invoke(
            {
                "display_name": "X",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )

        assert result.success is False
        assert "自动补齐异常" in result.error
        assert "ValueError" in result.error
        assert "自动补齐超时" not in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reconcile_registers_only_missing_predefined_members(
            self, db, message_bus, t
    ):
        """reconcile 以落库 roster 为期望差集：已在册成员不重复拉起。"""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            predefined_members=[
                TeamMemberSpec(
                    member_name="dev-1",
                    display_name="Dev One",
                    desc="dev",
                    prompt="p",
                ),
                TeamMemberSpec(
                    member_name="qa-1",
                    display_name="QA One",
                    desc="qa",
                    prompt="p",
                ),
            ],
        )
        spawned: list[str] = []

        async def _roster(team_name, status=None):
            return [
                SimpleNamespace(member_name="leader1"),
                SimpleNamespace(member_name="qa-1"),
            ]

        async def _spawn(**kwargs):
            spawned.append(kwargs["member_name"])
            # 与 build_team 的注册点同参：补齐路径不得重新引入冗余
            # team_exists 探针（恢复路径恰在 DB 受压时使用）。
            assert kwargs["skip_team_exists"] is True
            return MemberOpResult.success()

        backend.db.member.get_team_members = _roster  # type: ignore[method-assign]
        backend.spawn_member = _spawn  # type: ignore[method-assign]

        report = await backend.reconcile_predefined_members()

        assert spawned == ["dev-1"]
        assert report.expected == 3
        assert report.present == 3
        assert report.created == ["dev-1"]
        assert report.complete is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reconcile_restores_missing_leader_row(self, db, message_bus):
        """团队行已落库、leader 行缺失 → reconcile 用与初建相同的参数补回
        leader 行（BUSY/RUNNING/BUILD_MODE、留存显示名），expected/present
        才可能相等。"""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
        )
        backend.leader_display_name = "Leader Display"
        backend.leader_desc = "PM"
        await db.team.create_team(
            team_name="test_team",
            display_name="X",
            leader_member_name="leader1",
        )
        spawned: list[dict] = []

        async def _roster(team_name, status=None):
            return []

        async def _spawn(**kwargs):
            spawned.append(kwargs)
            return MemberOpResult.success()

        backend.db.member.get_team_members = _roster  # type: ignore[method-assign]
        backend.spawn_member = _spawn  # type: ignore[method-assign]

        report = await backend.reconcile_predefined_members()

        assert [call["member_name"] for call in spawned] == ["leader1"]
        leader_call = spawned[0]
        assert leader_call["display_name"] == "Leader Display"
        assert leader_call["desc"] == "PM"
        assert leader_call["status"] == MemberStatus.BUSY
        assert leader_call["execution_status"] == ExecutionStatus.RUNNING
        assert leader_call["mode"] == MemberMode.BUILD_MODE
        assert leader_call["skip_team_exists"] is True
        assert report.created == ["leader1"]
        assert report.expected == 1
        assert report.present == 1
        assert report.complete is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reconcile_uses_ctx_leader_identity_without_build(
            self, db, message_bus
    ):
        """leader 身份来自构造期 ctx 注入：从未跑过 build_team 的 backend
        也能按同一身份补 leader 行（不依赖"先 build 过"的隐式时序）。"""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            leader_display_name="Ctx Leader",
            leader_desc="ctx desc",
        )
        await db.team.create_team(
            team_name="test_team",
            display_name="X",
            leader_member_name="leader1",
        )
        spawned: list[dict] = []

        async def _roster(team_name, status=None):
            return []

        async def _spawn(**kwargs):
            spawned.append(kwargs)
            return MemberOpResult.success()

        backend.db.member.get_team_members = _roster  # type: ignore[method-assign]
        backend.spawn_member = _spawn  # type: ignore[method-assign]

        report = await backend.reconcile_predefined_members()

        assert [call["member_name"] for call in spawned] == ["leader1"]
        assert spawned[0]["display_name"] == "Ctx Leader"
        assert spawned[0]["desc"] == "ctx desc"
        assert report.complete is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_partial_build_restores_leader_and_returns_success(
            self, db, message_bus, t
    ):
        """leader 是 create_team 后第一个写 member 的成员：它失败后补齐成功，
        工具按 success 返回，leader 行状态与初建一致。"""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            predefined_members=[
                TeamMemberSpec(
                    member_name="dev-1",
                    display_name="Dev One",
                    desc="dev",
                    prompt="p",
                ),
            ],
        )
        tool = BuildTeamTool(backend, t)
        original_spawn = backend.spawn_member
        leader_attempts = 0

        async def _flaky_spawn(**kwargs):
            nonlocal leader_attempts
            if kwargs["member_name"] == "leader1":
                leader_attempts += 1
                if leader_attempts == 1:
                    raise RuntimeError("db read watchdog tripped")
            return await original_spawn(**kwargs)

        backend.spawn_member = _flaky_spawn  # type: ignore[method-assign]

        result = await tool.invoke(
            {
                "display_name": "X",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "PM",
            }
        )

        assert result.success is True, result.error
        assert "leader1" in result.data["reconciled_members"]
        leader_row = await db.member.get_member("leader1", "test_team")
        assert leader_row is not None
        assert leader_row.status == MemberStatus.BUSY.value
        assert await db.member.get_member("dev-1", "test_team") is not None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reconcile_refuses_leader_restore_on_name_mismatch(
            self, db, message_bus
    ):
        """team_info 记录的 leader 名与当前调用者不一致 → 拒绝补 leader，
        避免把另一个 leader 的团队改写。"""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
        )
        await db.team.create_team(
            team_name="test_team",
            display_name="X",
            leader_member_name="other-leader",
        )
        spawned: list[str] = []

        async def _roster(team_name, status=None):
            return []

        async def _spawn(**kwargs):
            spawned.append(kwargs["member_name"])
            return MemberOpResult.success()

        backend.db.member.get_team_members = _roster  # type: ignore[method-assign]
        backend.spawn_member = _spawn  # type: ignore[method-assign]

        report = await backend.reconcile_predefined_members()

        assert spawned == []
        assert report.present == 0
        assert report.complete is False
        assert any("restore skipped" in item.reason for item in report.failed)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_successful_build_rearms_circuit(self, db, message_bus, t, monkeypatch):
        """A successful build resets the counter so a later failure starts fresh."""
        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
        )
        tool = BuildTeamTool(backend, t)
        _patch_create_team_boom(backend, monkeypatch)
        bad_args = {
            "display_name": "X",
            "team_desc": "d",
            "leader_display_name": "L",
            "leader_desc": "d",
        }
        await tool.invoke(bad_args)
        assert backend.consecutive_build_failures == 1

        monkeypatch.undo()  # 解除 create_team 爆破——成功路径需要真 DAO
        ok = await tool.invoke(
            {
                "display_name": "OK Team",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )
        assert ok.success is True
        assert backend.consecutive_build_failures == 0
        assert backend.build_circuit_open is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_success_does_not_fire_failure_callback(self, db, message_bus, t):
        """Successful build never touches the failure callback."""
        failures: list[str] = []

        async def _on_failed(error: str) -> None:
            failures.append(error)

        backend = TeamBackend(
            team_name="test_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            on_team_build_failed=_on_failed,
        )
        tool = BuildTeamTool(backend, t)
        result = await tool.invoke(
            {
                "display_name": "OK Team",
                "team_desc": "d",
                "leader_display_name": "L",
                "leader_desc": "d",
            }
        )

        assert result.success is True
        assert failures == []


class TestCleanTeamTool:
    """Test CleanTeamTool"""

    @pytest.mark.level0
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = CleanTeamTool(agent_team, t)
        assert tool.card.name == "clean_team"
        assert tool.card.id == "team.clean_team"
        assert tool.team == agent_team

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_success(self, agent_team, t, sample_agent_card, db):
        """Test invoking clean team tool successfully"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        # Shutdown member
        await db.member.update_member_status("member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value)
        await db.member.update_member_status("member1", "test_team", MemberStatus.SHUTDOWN.value)

        tool = CleanTeamTool(agent_team, t)
        result = await tool.invoke({})

        assert result.success is True
        assert result.data["team_name"] == agent_team.team_name

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_fails_when_members_not_shutdown(self, agent_team, t, sample_agent_card):
        """Test invoking clean team tool fails when members not shutdown"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)

        tool = CleanTeamTool(agent_team, t)
        result = await tool.invoke({})

        assert result.success is False
        assert "shutdown_member" in result.error


class TestCleanTeamLifecycleGate:
    """clean_team is wired only when lifecycle == 'temporary'."""

    @pytest.mark.level0
    def test_temporary_leader_has_clean_team(self, agent_team):
        """Temporary leader keeps the tear-down tool — the leader is the
        only one who can wind a temporary team down."""
        from openjiuwen.agent_teams.tools.team_tools import create_team_tools

        tools = create_team_tools(role="leader", agent_team=agent_team, lifecycle="temporary")
        names = {tool.card.name for tool in tools}
        assert "clean_team" in names

    @pytest.mark.level0
    def test_persistent_leader_drops_clean_team(self, agent_team):
        """Persistent leader must not see clean_team — operator SDK facades
        own tear-down, exposing it mid-round races pool invariants."""
        from openjiuwen.agent_teams.tools.team_tools import create_team_tools

        tools = create_team_tools(role="leader", agent_team=agent_team, lifecycle="persistent")
        names = {tool.card.name for tool in tools}
        assert "clean_team" not in names
        assert "build_team" in names


# ========== Member Management Tools ==========


class TestSpawnTools:
    """Per-role spawn tools: flat schemas, straight-line invoke, no role branching."""

    # ----- spawn_teammate -----

    @pytest.mark.level0
    def test_teammate_initialization(self, agent_team, t):
        """spawn_teammate exposes a flat teammate-only schema."""
        tool = SpawnTeammateTool(agent_team, t)
        assert tool.card.name == "spawn_teammate"
        assert tool.card.id == "team.spawn_teammate"
        assert tool.team == agent_team
        props = tool.card.input_params["properties"]
        # Flat schema — no role_type discriminator, no foreign-role fields.
        assert "role_type" not in props
        assert "cli_agent" not in props
        assert "mailbox_inject_mode" not in props
        assert set(tool.card.input_params["required"]) == {"member_name", "display_name", "desc"}

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_teammate_success(self, agent_team, t):
        """A teammate is spawned with role_type=teammate."""
        tool = SpawnTeammateTool(agent_team, t)
        result = await tool.invoke(
            {"member_name": "member1", "display_name": "Member One", "desc": "Test member", "prompt": "Member prompt"}
        )
        assert result.success is True
        assert result.error is None
        assert result.data["role_type"] == "teammate"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_teammate_forwards_model_name_to_allocator(self, agent_team, t):
        """model_name is forwarded to the allocator callback."""
        seen: list[str | None] = []

        def allocator(model_name: str | None):
            seen.append(model_name)
            return None

        tool = SpawnTeammateTool(agent_team, t, model_config_allocator=allocator)
        result = await tool.invoke(
            {"member_name": "member-m", "display_name": "M", "desc": "d", "model_name": "gpt-4"}
        )
        assert result.success is True, result.error
        assert seen == ["gpt-4"]

    @pytest.mark.asyncio
    @pytest.mark.level0
    @pytest.mark.parametrize(
        "bad_name",
        [
            "后端开发1",
            "Member1",
            "backend_dev_1",
            "backend dev",
            "backend.dev",
            "1backend",
            "-backend",
            "",
        ],
    )
    async def test_member_name_rejects_non_portable(self, agent_team, t, bad_name):
        """member_name must follow DNS-label kebab-case (validated in the shared base)."""
        tool = SpawnTeammateTool(agent_team, t)
        result = await tool.invoke({"member_name": bad_name, "display_name": "x", "desc": "x"})
        assert result.success is False
        assert "Invalid member_name" in (result.error or "")

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_member_name_accepts_kebab_case(self, agent_team, t):
        """Lowercase kebab-case names with a leading letter pass validation."""
        tool = SpawnTeammateTool(agent_team, t)
        result = await tool.invoke({"member_name": "backend-dev-1", "display_name": "Backend Dev", "desc": "ok"})
        assert result.success is True, result.error
        assert result.data["member_name"] == "backend-dev-1"

    # ----- spawn_human_agent -----

    @pytest.mark.level0
    def test_human_agent_schema_omits_model_and_prompt(self, agent_team, t):
        """Human members run on the framework template — the schema must not
        even expose model_name / prompt (no field to misuse)."""
        tool = SpawnHumanAgentTool(agent_team, t)
        assert tool.card.name == "spawn_human_agent"
        props = tool.card.input_params["properties"]
        assert "model_name" not in props
        assert "prompt" not in props
        assert set(props) == {"member_name", "display_name", "desc"}

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_human_agent_blocked_when_hitt_disabled(self, agent_team, t):
        """HITT-off team rejects spawn_human_agent at the tool layer (defensive)."""
        tool = SpawnHumanAgentTool(agent_team, t)
        result = await tool.invoke({"member_name": "alice", "display_name": "Alice", "desc": "Domain expert"})
        assert result.success is False
        assert "HITT capability is disabled" in (result.error or "")

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_human_agent_success(self, db, message_bus, t):
        """HITT engaged → human_agent gets spawned."""
        await db.team.create_team(team_name="hitt_tools_team_ok", display_name="t", leader_member_name="leader1")
        team = TeamBackend(
            team_name="hitt_tools_team_ok",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            enable_hitt=True,
        )
        tool = SpawnHumanAgentTool(team, t)
        result = await tool.invoke({"member_name": "alice", "display_name": "Alice", "desc": "Domain expert"})
        assert result.success is True, result.error
        assert result.data["role_type"] == "human_agent"
        assert await team.is_human_agent("alice") is True

    # ----- spawn_external_cli -----

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_external_cli_requires_cli_agent(self, agent_team, t):
        """An empty cli_agent is rejected at the tool layer."""
        tool = SpawnExternalCliTool(agent_team, t)
        result = await tool.invoke(
            {"member_name": "cli-1", "display_name": "CLI One", "desc": "external cli worker", "cli_agent": ""}
        )
        assert result.success is False
        assert "cli_agent" in (result.error or "")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_external_cli_undeclared_fails(self, agent_team, t):
        """A cli_agent absent from external_cli_agents is rejected (capability ceiling)."""
        tool = SpawnExternalCliTool(agent_team, t)
        result = await tool.invoke(
            {"member_name": "cli-2", "display_name": "CLI Two", "prompt": "worker", "cli_agent": "claude"}
        )
        assert result.success is False
        assert "not declared" in (result.error or "")

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_external_cli_success(self, db, message_bus, t):
        """A declared cli_agent registers the external-CLI member."""
        await db.team.create_team(team_name="ext_cli_tools_team", display_name="Ext", leader_member_name="leader1")
        team = TeamBackend(
            team_name="ext_cli_tools_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            external_cli_agents=[ExternalCliAgentSpec(cli_agent="claude")],
        )
        tool = SpawnExternalCliTool(team, t)
        result = await tool.invoke(
            {"member_name": "claude-1", "display_name": "Claude One", "prompt": "reviewer", "cli_agent": "claude"}
        )
        assert result.success is True, result.error
        assert result.data["role_type"] == "external_cli"
        assert result.data["cli_agent"] == "claude"
        assert team.is_external_cli_agent("claude-1")


class TestSpawnToolCapabilityGate:
    """The three non-teammate spawn tools are wired only when the matching
    team capability is engaged; spawn_teammate is always available."""

    @pytest.mark.level0
    def test_default_team_only_has_spawn_teammate(self, agent_team):
        """A plain team (no HITT / Bridge / external CLI) exposes only spawn_teammate."""
        from openjiuwen.agent_teams.tools.team_tools import create_team_tools

        names = {tool.card.name for tool in create_team_tools(role="leader", agent_team=agent_team)}
        assert "spawn_teammate" in names
        assert "spawn_human_agent" not in names
        assert "spawn_bridge_agent" not in names
        assert "spawn_external_cli" not in names

    @pytest.mark.level0
    def test_all_capabilities_wire_all_spawn_tools(self, db, message_bus):
        """HITT + Bridge + external CLI together expose all four spawn tools."""
        from openjiuwen.agent_teams.tools.team_tools import create_team_tools

        team = TeamBackend(
            team_name="caps_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            enable_hitt=True,
            enable_bridge=True,
            external_cli_agents=[ExternalCliAgentSpec(cli_agent="claude")],
        )
        names = {tool.card.name for tool in create_team_tools(role="leader", agent_team=team)}
        assert {"spawn_teammate", "spawn_human_agent", "spawn_bridge_agent", "spawn_external_cli"} <= names

    @pytest.mark.level1
    def test_hitt_only_wires_human_agent(self, db, message_bus):
        """HITT on, Bridge / external CLI off → only spawn_human_agent joins spawn_teammate."""
        from openjiuwen.agent_teams.tools.team_tools import create_team_tools

        team = TeamBackend(
            team_name="hitt_only_team",
            member_name="leader1",
            is_leader=True,
            db=db,
            messager=message_bus,
            enable_hitt=True,
        )
        names = {tool.card.name for tool in create_team_tools(role="leader", agent_team=team)}
        assert "spawn_teammate" in names
        assert "spawn_human_agent" in names
        assert "spawn_bridge_agent" not in names
        assert "spawn_external_cli" not in names


class TestShutdownMemberTool:
    """Test ShutdownMemberTool"""

    @pytest.mark.level0
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = ShutdownMemberTool(agent_team, t)
        assert tool.card.name == "shutdown_member"
        assert tool.card.id == "team.shutdown_member"
        assert tool.team == agent_team

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_success(self, agent_team, t, sample_agent_card, db):
        """Test invoking shutdown member tool successfully"""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            status=MemberStatus.READY,
        )

        tool = ShutdownMemberTool(agent_team, t)
        result = await tool.invoke({"member_name": "member1", "force": False})

        assert result.success is True
        assert result.error is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_with_force(self, agent_team, t, sample_agent_card, db):
        """Test invoking shutdown member tool with force option"""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            status=MemberStatus.READY,
        )

        tool = ShutdownMemberTool(agent_team, t)
        result = await tool.invoke({"member_name": "member1", "force": True})

        assert result.success is True

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_member_not_found(self, agent_team, t):
        """Test invoking shutdown member tool for non-existent member"""
        tool = ShutdownMemberTool(agent_team, t)
        result = await tool.invoke({"member_name": "nonexistent"})

        assert result.success is False
        assert result.error is not None


class TestApprovePlanTool:
    """Test ApprovePlanTool"""

    @staticmethod
    async def _submit_member_plan(agent_team, member_name: str = "member1"):
        task = await agent_team.task_manager.add(title="Plan task", content="Do work")
        assert task.ok
        assign_result = await agent_team.task_manager.assign(task.task_id, member_name)
        assert assign_result.ok

        member_task_manager = TeamTaskManager(
            team_name=agent_team.team_name,
            member_name=member_name,
            db=agent_team.db,
            messager=agent_team.messager,
            plans_dir=agent_team.task_manager.plans_dir,
            team_plan_id=agent_team.task_manager.team_plan_id,
        )
        plan_path = agent_team.task_manager.plans_dir / "draft-plan.md"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")
        submit_result = await member_task_manager.submit_plan(
            task.task_id,
            plan_path=str(plan_path),
        )
        assert submit_result["success"] is True
        return task, submit_result["plan_id"]

    @pytest.mark.level0
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = ApprovePlanTool(agent_team, t)
        assert tool.card.name == "approve_plan"
        assert tool.card.id == "team.approve_plan"
        assert tool.team == agent_team

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_approve(self, agent_team, t, sample_agent_card):
        """Test invoking approve plan tool to approve"""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            mode=MemberMode.PLAN_MODE,
        )
        task, plan_id = await self._submit_member_plan(agent_team)

        tool = ApprovePlanTool(agent_team, t)
        result = await tool.invoke({"plan_id": plan_id, "approved": True, "feedback": "Great plan!"})

        assert result.success is True
        assert result.error is None
        approved_task = await agent_team.task_manager.get(task.task_id)
        assert approved_task.status == TaskStatus.IN_PROGRESS.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_requires_plan_id(self, agent_team, t, sample_agent_card):
        """Test invoking approve plan tool requires plan_id."""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            mode=MemberMode.PLAN_MODE,
        )
        task, _ = await self._submit_member_plan(agent_team)

        tool = ApprovePlanTool(agent_team, t)
        result = await tool.invoke({"task_id": task.task_id, "approved": True, "feedback": "Great plan!"})

        assert result.success is False
        approved_task = await agent_team.task_manager.get(task.task_id)
        assert approved_task.status == TaskStatus.PLANNING.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_reject(self, agent_team, t, sample_agent_card):
        """Test invoking approve plan tool to reject"""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            mode=MemberMode.PLAN_MODE,
        )
        task, plan_id = await self._submit_member_plan(agent_team)

        tool = ApprovePlanTool(agent_team, t)
        result = await tool.invoke({"plan_id": plan_id, "approved": False, "feedback": "Please revise"})

        assert result.success is True
        rejected_task = await agent_team.task_manager.get(task.task_id)
        assert rejected_task.status == TaskStatus.PLANNING.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_member_not_found(self, agent_team, t):
        """Test invoking approve plan tool for a non-existent plan."""
        tool = ApprovePlanTool(agent_team, t)
        result = await tool.invoke({"plan_id": "missing-plan", "approved": True})

        assert result.success is False


class TestApproveToolCallTool:
    """Test ApproveToolCallTool."""

    @pytest.mark.level0
    def test_initialization(self, agent_team, t):
        tool = ApproveToolCallTool(agent_team, t)
        assert tool.card.name == "approve_tool"
        assert tool.card.id == "team.approve_tool"
        assert tool.team == agent_team

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_approve(self, agent_team, t, sample_agent_card):
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
        )

        tool = ApproveToolCallTool(agent_team, t)
        result = await tool.invoke(
            {
                "member_name": "member1",
                "tool_call_id": "call-1",
                "approved": True,
                "feedback": "approved",
                "auto_confirm": True,
            }
        )

        assert result.success is True
        assert result.error is None


class TestListMembersTool:
    """Test ListMembersTool"""

    @pytest.mark.level0
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = ListMembersTool(agent_team, t)
        assert tool.card.name == "list_members"
        assert tool.card.id == "team.list_members"
        assert tool.team == agent_team

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_empty(self, agent_team, t):
        """Test invoking list members tool when empty"""
        tool = ListMembersTool(agent_team, t)
        result = await tool.invoke({})

        assert result.success is True
        assert result.data["count"] == 0
        assert result.data["members"] == []

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_invoke_with_members(self, agent_team, t, sample_agent_card):
        """Test invoking list members tool with members"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        await agent_team.spawn_member(member_name="member2", display_name="Member Two", agent_card=sample_agent_card)

        tool = ListMembersTool(agent_team, t)
        result = await tool.invoke({})

        assert result.success is True
        assert result.data["count"] == 2
        member_ids = [m["member_name"] for m in result.data["members"]]
        assert "member1" in member_ids
        assert "member2" in member_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_projects_roster_columns_only(self, agent_team, t, sample_agent_card):
        """Roster entries carry only name/display_name/status, no heavy columns."""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)

        tool = ListMembersTool(agent_team, t)
        result = await tool.invoke({})

        assert result.success is True
        member = result.data["members"][0]
        assert set(member) == {"member_name", "display_name", "status"}


# ========== Task Management Tools (V2) ==========


class TestTaskCreateTool:
    """Test TaskCreateTool (create tasks)"""

    @pytest.mark.level0
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = TaskCreateTool(agent_team, t)
        assert tool.card.name == "create_task"
        assert tool.card.id == "team.create_task"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_single_task(self, agent_team, t):
        """Test creating a single task"""
        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke({"tasks": [{"title": "Task 1", "content": "Content 1"}]})

        assert result.success is True
        assert result.data["title"] == "Task 1"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_batch_tasks(self, agent_team, t):
        """Test batch task creation"""
        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke(
            {
                "tasks": [
                    {"title": "Task 1", "content": "Content 1"},
                    {"title": "Task 2", "content": "Content 2"},
                    {"title": "Task 3", "content": "Content 3"},
                ]
            }
        )

        assert result.success is True
        assert result.data["count"] == 3
        assert len(result.data["tasks"]) == 3

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_batch_with_forward_references(self, agent_team, t):
        """depends_on may reference tasks created later in the same call."""
        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke(
            {
                "tasks": [
                    {"task_id": "final", "title": "Final", "content": "c", "depends_on": ["a1", "a2"]},
                    {"task_id": "a1", "title": "A1", "content": "c"},
                    {"task_id": "a2", "title": "A2", "content": "c"},
                ]
            }
        )

        assert result.success is True, result.error
        statuses = {task["task_id"]: task["status"] for task in result.data["tasks"]}
        assert statuses["final"] == TaskStatus.BLOCKED.value
        assert statuses["a1"] == TaskStatus.PENDING.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_batch_atomic_failure(self, agent_team, t):
        """A bad reference fails the whole call; nothing is created."""
        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke(
            {
                "tasks": [
                    {"task_id": "good", "title": "Good", "content": "c"},
                    {"task_id": "bad", "title": "Bad", "content": "c", "depends_on": ["ghost"]},
                ]
            }
        )

        assert result.success is False
        assert "ghost" in result.error
        assert await agent_team.task_manager.get("good") is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_empty_tasks(self, agent_team, t):
        """Test with empty tasks list"""
        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke({"tasks": []})

        assert result.success is False
        assert result.error is not None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_task_with_depended_by(self, agent_team, t):
        """Test creating a task with reverse dependencies (depended_by)"""
        # Create a base task first
        base = await agent_team.task_manager.add(title="Base Task", content="Base content")

        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke(
            {
                "tasks": [
                    {
                        "title": "Priority Task",
                        "content": "Priority content",
                        "depended_by": [base.task_id],
                    }
                ]
            }
        )

        assert result.success is True
        assert result.data["title"] == "Priority Task"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_task_rejects_in_batch_depended_by(self, agent_team, t):
        """depended_by pointing at a task of the same call is rejected."""
        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke(
            {
                "tasks": [
                    {"task_id": "up", "title": "Up", "content": "c"},
                    {"task_id": "down", "title": "Down", "content": "c", "depended_by": ["up"]},
                ]
            }
        )

        assert result.success is False
        assert "depends_on" in result.error
        assert await agent_team.task_manager.get("up") is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_task_rejects_duplicate_ids_in_call(self, agent_team, t):
        """Duplicate task_id within one call is rejected at the boundary."""
        tool = TaskCreateTool(agent_team, t)
        result = await tool.invoke(
            {
                "tasks": [
                    {"task_id": "same", "title": "First", "content": "c"},
                    {"task_id": "same", "title": "Second", "content": "c"},
                ]
            }
        )

        assert result.success is False
        assert "same" in result.error


class TestUpdateTaskTool:
    """Test UpdateTaskTool (leader: content update + cancel)"""

    @pytest.mark.level1
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = UpdateTaskTool(agent_team, t)
        assert tool.card.name == "update_task"
        assert tool.card.id == "team.update_task"
        props = tool.card.input_params["properties"]
        assert "task_id" in props
        assert "status" in props
        assert "title" in props
        assert "content" in props

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_update_content(self, agent_team, t):
        """Test updating task content"""
        task = await agent_team.task_manager.add(title="Original", content="Original Content")

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke(
            {
                "task_id": task.task_id,
                "title": "Updated Title",
                "content": "Updated Content",
            }
        )

        assert result.success is True
        assert result.data["status"] == "updated"
        assert "title" in result.data["updated_fields"]
        assert "content" in result.data["updated_fields"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_task(self, agent_team, t):
        """Test cancelling a task"""
        task = await agent_team.task_manager.add(title="Task to Cancel", content="Content")

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke(
            {
                "task_id": task.task_id,
                "status": "cancelled",
            }
        )

        assert result.success is True
        assert result.data["task_id"] == task.task_id
        assert result.data["status"] == "cancelled"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_tasks(self, agent_team, t, db):
        """Test cancel all tasks via task_id='*'"""
        await db.task.create_task("task1", "test_team", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "test_team", "Task 2", "Content 2", "in_progress")

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke({"task_id": "*", "status": "cancelled"})

        assert result.success is True
        assert result.data["cancelled_count"] == 2

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_assign_task(self, agent_team, t, sample_agent_card, db):
        """Test assigning a task to a member"""
        await db.member.create_member(
            member_name="dev-1",
            team_name="test_team",
            display_name="Dev",
            agent_card=sample_agent_card.model_dump_json(),
            status=MemberStatus.READY,
        )
        task = await agent_team.task_manager.add(title="Task", content="Content")

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke(
            {
                "task_id": task.task_id,
                "assignee": "dev-1",
            }
        )

        assert result.success is True
        assert "assignee" in result.data["updated_fields"]

        # Verify assignee is set in DB
        updated = await agent_team.task_manager.get(task.task_id)
        assert updated.assignee == "dev-1"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_assign_reassigns_to_new_member(self, agent_team, t, sample_agent_card, db):
        """Reassigning a claimed task moves it to the new member without a
        member-wide cancel: the former owner is notified via a targeted
        TASK_REVOKED event, and cancel_member is never called."""
        for member_name in ("dev-1", "dev-2"):
            await db.member.create_member(
                member_name=member_name,
                team_name="test_team",
                display_name=member_name,
                agent_card=sample_agent_card.model_dump_json(),
                status=MemberStatus.READY,
            )
        task = await agent_team.task_manager.add(title="Task", content="Content")
        await db.task.claim_task(task.task_id, "dev-1")
        agent_team.cancel_member = AsyncMock()

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke(
            {
                "task_id": task.task_id,
                "assignee": "dev-2",
            }
        )

        assert result.success is True
        assert "assignee" in result.data["updated_fields"]
        updated = await agent_team.task_manager.get(task.task_id)
        assert updated.assignee == "dev-2"

        # The former owner is not force-cancelled — only the one task moves.
        agent_team.cancel_member.assert_not_awaited()
        # A targeted TASK_REVOKED notifies the former assignee (dev-1).
        revoked = [
            call.kwargs["message"]
            for call in agent_team.messager.publish.call_args_list
            if call.kwargs.get("message") is not None
               and call.kwargs["message"].event_type == TeamEvent.TASK_REVOKED
        ]
        assert len(revoked) == 1
        assert revoked[0].payload["member_name"] == "dev-1"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_dependencies(self, agent_team, t):
        """Test adding dependencies to a task"""
        upstream = await agent_team.task_manager.add(title="Upstream", content="First")
        downstream = await agent_team.task_manager.add(title="Downstream", content="Second")

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke(
            {
                "task_id": downstream.task_id,
                "add_blocked_by": [upstream.task_id],
            }
        )

        assert result.success is True
        assert "blocked_by" in result.data["updated_fields"]

        # Verify task is now blocked
        updated = await agent_team.task_manager.get(downstream.task_id)
        assert updated.status == "blocked"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_no_update_specified(self, agent_team, t):
        """Test with no update fields"""
        task = await agent_team.task_manager.add(title="Task", content="Content")

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke({"task_id": task.task_id})

        assert result.success is False
        assert "No update specified" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_add_blocked_by_rejects_cycle(self, agent_team, t):
        """add_blocked_by must reject edges that would close a cycle.

        Regression guard: this path used to skip cycle detection entirely
        because it routed through a primitive that was missing the check.
        """
        a = await agent_team.task_manager.add(title="A", content="c")
        b = await agent_team.task_manager.add(title="B", content="c", dependencies=[a.task_id])

        tool = UpdateTaskTool(agent_team, t)
        # b -> a already; trying to make a -> b would close A -> B -> A.
        result = await tool.invoke(
            {
                "task_id": a.task_id,
                "add_blocked_by": [b.task_id],
            }
        )

        assert result.success is False
        assert "Circular dependency" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_cancel_unblocks_downstream(self, agent_team, t):
        """Cancelling a task via update_task unblocks anything that
        depended on it. Mirrors the bug-fix coverage in test_database
        but exercises the full tool boundary."""
        upstream = await agent_team.task_manager.add(title="Up", content="c")
        downstream = await agent_team.task_manager.add(title="Down", content="c", dependencies=[upstream.task_id])
        assert downstream.status == "blocked"

        tool = UpdateTaskTool(agent_team, t)
        result = await tool.invoke({"task_id": upstream.task_id, "status": "cancelled"})
        assert result.success is True

        refreshed = await agent_team.task_manager.get(downstream.task_id)
        assert refreshed.status == "pending"


class TestViewTaskToolV2:
    """Test ViewTaskToolV2 (unified task viewing)"""

    @pytest.mark.level1
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = ViewTaskToolV2(agent_team.task_manager, t)
        assert tool.card.name == "view_task"
        assert tool.card.id == "team.view_task"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_get_single_task(self, agent_team, t):
        """Test get action returns detail with blocked_by and blocks"""
        tm = agent_team.task_manager
        task = await tm.add(title="Single Task", content="Content")

        tool = ViewTaskToolV2(tm, t)
        result = await tool.invoke({"action": "get", "task_id": task.task_id})

        assert result.success is True
        assert result.data["task_id"] == task.task_id
        assert result.data["title"] == "Single Task"
        assert result.data["content"] == "Content"
        assert result.data["blocked_by"] == []
        assert result.data["blocks"] == []
        assert "team_id" not in result.data

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_get_with_dependencies(self, agent_team, t):
        """Test get action returns correct blocked_by and blocks"""
        tm = agent_team.task_manager
        upstream = await tm.add(title="Upstream", content="Do first")
        downstream = await tm.add(
            title="Downstream",
            content="Do second",
            dependencies=[upstream.task_id],
        )

        tool = ViewTaskToolV2(tm, t)

        # downstream is blocked by upstream
        result = await tool.invoke({"action": "get", "task_id": downstream.task_id})
        assert result.success is True
        assert upstream.task_id in result.data["blocked_by"]

        # upstream blocks downstream
        result = await tool.invoke({"action": "get", "task_id": upstream.task_id})
        assert result.success is True
        assert downstream.task_id in result.data["blocks"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_get_task_not_found(self, agent_team, t):
        """Test get action for a non-existent task"""
        tool = ViewTaskToolV2(agent_team.task_manager, t)
        result = await tool.invoke({"action": "get", "task_id": "nonexistent"})

        assert result.success is False
        assert "not found" in result.error.lower()

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_get_without_task_id(self, agent_team, t):
        """Test get action without task_id"""
        tool = ViewTaskToolV2(agent_team.task_manager, t)
        result = await tool.invoke({"action": "get"})

        assert result.success is False
        assert result.error is not None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_list_tasks_by_status(self, agent_team, t, db):
        """Test list action returns summary with blocked_by, no content"""
        await db.task.create_task("task1", "test_team", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "test_team", "Task 2", "Content 2", "in_progress")
        await db.task.create_task("task3", "test_team", "Task 3", "Content 3", "completed")

        tool = ViewTaskToolV2(agent_team.task_manager, t)
        result = await tool.invoke({"action": "list", "status": "pending"})

        assert result.success is True
        assert result.data["count"] == 1
        task_summary = result.data["tasks"][0]
        assert task_summary["title"] == "Task 1"
        assert "blocked_by" in task_summary
        assert "content" not in task_summary
        assert "team_id" not in task_summary

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_default_action_is_list(self, agent_team, t, db):
        """Test default action is list (returns all tasks, not just pending)"""
        await db.task.create_task("task1", "test_team", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "test_team", "Task 2", "Content 2", "in_progress")
        await db.task.create_task("task3", "test_team", "Task 3", "Content 3", "completed")

        tool = ViewTaskToolV2(agent_team.task_manager, t)
        result = await tool.invoke({})

        assert result.success is True
        assert result.data["count"] == 3

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_claimable(self, agent_team, t, db):
        """Test claimable action returns only pending tasks"""
        await db.task.create_task("task1", "test_team", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "test_team", "Task 2", "Content 2", "in_progress")
        await db.task.create_task("task3", "test_team", "Task 3", "Content 3", "completed")

        tool = ViewTaskToolV2(agent_team.task_manager, t)
        result = await tool.invoke({"action": "claimable"})

        assert result.success is True
        assert result.data["count"] == 1
        assert result.data["tasks"][0]["task_id"] == "task1"


# ========== Task Execution Tools ==========


class TestClaimTaskTool:
    """Test ClaimTaskTool (member: claim + complete)"""

    @pytest.mark.level1
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = ClaimTaskTool(agent_team.task_manager, t)
        assert tool.card.name == "claim_task"
        assert tool.card.id == "team.claim_task"
        props = tool.card.input_params["properties"]
        assert "task_id" in props
        assert "status" in props
        assert tool.card.input_params["required"] == ["task_id", "status"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_claim_via_status(self, agent_team, t, sample_agent_card, db):
        """Test claiming a task by setting status=claimed"""
        await db.member.create_member(
            member_name="leader1",
            team_name="test_team",
            display_name="Leader",
            agent_card=sample_agent_card.model_dump_json(),
            status=MemberStatus.READY,
        )
        tm = agent_team.task_manager
        task = await tm.add(title="Test Task", content="Test content")

        tool = ClaimTaskTool(tm, t)
        result = await tool.invoke({"task_id": task.task_id, "status": "claimed"})

        assert result.success is True
        assert "status" in result.data["updated_fields"]
        assert result.data["status_change"]["to"] == "in_progress"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_complete_via_status(self, agent_team, t, sample_agent_card, db):
        """Test completing a task by setting status=completed"""
        from openjiuwen.agent_teams.schema.status import MemberMode

        await db.member.create_member(
            member_name="leader1",
            team_name="test_team",
            display_name="Leader",
            agent_card=sample_agent_card.model_dump_json(),
            status=MemberStatus.READY,
            mode=MemberMode.BUILD_MODE.value,
        )
        tm = agent_team.task_manager
        task = await tm.add(title="Test Task", content="Test content")
        await tm.claim(task.task_id)

        tool = ClaimTaskTool(tm, t)
        result = await tool.invoke({"task_id": task.task_id, "status": "completed"})

        assert result.success is True
        assert "status" in result.data["updated_fields"]
        assert result.data["status_change"]["to"] == "completed"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_task_not_found(self, agent_team, t):
        """Test updating a non-existent task"""
        tool = ClaimTaskTool(agent_team.task_manager, t)
        result = await tool.invoke({"task_id": "nonexistent", "status": "claimed"})

        assert result.success is False
        assert result.error == "Task not found"


# ========== Result Mapping ==========


class TestMappedToolOutput:
    """Test MappedToolOutput and map_result integration"""

    @pytest.mark.level1
    def test_str_returns_mapped_content(self):
        """MappedToolOutput.__str__ returns mapped content, not Pydantic repr"""
        output = MappedToolOutput.from_output(
            ToolOutput(success=True, data={"key": "value"}),
            mapped_content="Custom text for LLM",
        )
        assert str(output) == "Custom text for LLM"
        # underlying data still accessible
        assert output.success is True
        assert output.data == {"key": "value"}

    @pytest.mark.level1
    def test_claim_task_map_result_completed_guidance(self, agent_team, t):
        """ClaimTaskTool.map_result injects behavior guidance on completion"""
        tool = ClaimTaskTool(agent_team.task_manager, t)
        output = ToolOutput(
            success=True,
            data={
                "task_id": "t1",
                "updated_fields": ["status"],
                "status_change": {"from": "claimed", "to": "completed"},
            },
        )
        result = tool.map_result(output)
        assert "Task #t1 claimed → completed" in result
        assert "view_task" in result

    @pytest.mark.level1
    def test_claim_task_map_result_claimed_no_guidance(self, agent_team, t):
        """ClaimTaskTool.map_result does NOT inject guidance on claim"""
        tool = ClaimTaskTool(agent_team.task_manager, t)
        output = ToolOutput(
            success=True,
            data={
                "task_id": "t1",
                "updated_fields": ["status"],
                "status_change": {"from": "pending", "to": "claimed"},
            },
        )
        result = tool.map_result(output)
        assert "Task #t1 pending → claimed" in result
        assert "view_task" not in result

    @pytest.mark.level1
    def test_view_task_map_result_list(self, agent_team, t):
        """ViewTaskToolV2.map_result formats list view as compact lines"""
        tool = ViewTaskToolV2(agent_team.task_manager, t)
        output = ToolOutput(
            success=True,
            data={
                "tasks": [
                    {"task_id": "t1", "title": "Fix bug", "status": "pending", "assignee": None, "blocked_by": []},
                    {
                        "task_id": "t2",
                        "title": "Add test",
                        "status": "claimed",
                        "assignee": "dev-1",
                        "blocked_by": ["t1"],
                        "updated_at": 1_700_000_000_000,
                    },
                ],
                "count": 2,
            },
        )
        result = tool.map_result(output)
        assert "#t1 [pending] Fix bug" in result
        assert "(dev-1)" in result
        assert "[blocked by #t1]" in result
        # t2 carries updated_at → its line shows the absolute local time;
        # t1 has no updated_at → the None guard skips time rendering.
        assert "2023-11-" in result

    @pytest.mark.level1
    def test_view_task_map_result_get(self, agent_team, t):
        """ViewTaskToolV2.map_result formats detail view with dependencies"""
        tool = ViewTaskToolV2(agent_team.task_manager, t)
        output = ToolOutput(
            success=True,
            data={
                "task_id": "t1",
                "title": "Fix bug",
                "content": "Fix the login bug",
                "status": "claimed",
                "assignee": "dev-1",
                "blocked_by": [],
                "blocks": ["t2", "t3"],
                "updated_at": 1_700_000_000_000,
            },
        )
        result = tool.map_result(output)
        assert "Task #t1: Fix bug" in result
        assert "Content: Fix the login bug" in result
        assert "Blocks: #t2, #t3" in result
        assert "Updated:" in result

    @pytest.mark.level1
    def test_send_message_map_result(self, agent_team, t):
        """SendMessageTool.map_result formats routing summary"""
        tool = SendMessageTool(agent_team.message_manager, t)
        output = ToolOutput(
            success=True,
            data={"type": "message", "from": "leader", "to": "dev-1", "summary": None},
        )
        assert tool.map_result(output) == "Message Already sent from leader to dev-1 Success"

    @pytest.mark.level1
    def test_send_message_map_result_broadcast(self, agent_team, t):
        """SendMessageTool.map_result formats broadcast summary"""
        tool = SendMessageTool(agent_team.message_manager, t)
        output = ToolOutput(
            success=True,
            data={"type": "broadcast", "from": "leader", "summary": None},
        )
        assert (
                tool.map_result(output)
                == "Broadcast sent from leader (recipient count unavailable)"
        )

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_broadcast_audience_reports_reachable_and_unstarted(self, t):
        """广播受众与 _send 的"不可达不投递"口径一致，并单列未启动人数。"""
        from types import SimpleNamespace as _NS

        class _Team:
            async def list_member_roster(self):
                return [
                    _NS(status=MemberStatus.READY.value),
                    _NS(status=MemberStatus.SHUTDOWN.value),
                    _NS(status=MemberStatus.BUSY.value),
                    _NS(status=MemberStatus.UNSTARTED.value),
                ]

        tool = SendMessageTool(AsyncMock(), t, team=_Team())

        audience = await tool._broadcast_audience()
        assert audience is not None
        assert audience.roster_count == 4
        # SHUTDOWN is the only unreachable status; UNSTARTED stays reachable
        # (it reads the stored row when a real assignment starts it).
        assert audience.reachable_count == 3
        assert audience.unstarted_count == 1

    @pytest.mark.level1
    def test_send_message_map_result_broadcast_explains_unstarted(self, agent_team, t):
        """Zero branches distinguish empty vs all-shutdown rosters; a non-zero
        count with unstarted members must say the broadcast does not launch."""
        tool = SendMessageTool(agent_team.message_manager, t)

        empty = ToolOutput(
            success=True,
            data={"type": "broadcast", "from": "leader", "recipient_count": 0,
                  "roster_count": 0, "unstarted_count": 0},
        )
        assert "roster is empty" in tool.map_result(empty)

        all_shutdown = ToolOutput(
            success=True,
            data={"type": "broadcast", "from": "leader", "recipient_count": 0,
                  "roster_count": 2, "unstarted_count": 0},
        )
        assert "no reachable members remain" in tool.map_result(all_shutdown)

        with_unstarted = ToolOutput(
            success=True,
            data={"type": "broadcast", "from": "leader", "recipient_count": 3,
                  "roster_count": 3, "unstarted_count": 2},
        )
        text = tool.map_result(with_unstarted)
        assert "2 are not started" in text
        assert "does NOT launch members" in text

    @pytest.mark.level1
    def test_default_map_result_json(self, agent_team, t):
        """TeamTool default map_result returns JSON for data"""
        tool = ListMembersTool(agent_team, t)
        output = ToolOutput(
            success=True,
            data={"members": [{"member_name": "m1", "display_name": "Dev", "status": "ready"}], "count": 1},
        )
        # ListMembersTool overrides map_result, so test directly
        result = tool.map_result(output)
        assert "member_name=m1 display_name=Dev status=ready" in result


# ========== Messaging Tools ==========


class TestSendMessageTool:
    """Test SendMessageTool (merged send + broadcast)"""

    @pytest.mark.level1
    def test_initialization(self, agent_team, t):
        """Test tool initialization"""
        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        assert tool.card.name == "send_message"
        assert tool.card.id == "team.send_message"
        props = tool.card.input_params["properties"]
        assert "to" in props
        assert "content" in props
        assert "summary" in props

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_point_to_point(self, agent_team, t):
        """Test point-to-point message"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": "member2", "content": "Hello"})

        assert result.success is True
        assert result.data["type"] == "message"
        assert result.data["to"] == "member2"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_broadcast(self, agent_team, t):
        """Test broadcast message with to='*'"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": "*", "content": "Hello everyone"})

        assert result.success is True
        assert result.data["type"] == "broadcast"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_with_summary(self, agent_team, t):
        """Test message with summary field"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke(
            {
                "to": "member2",
                "content": "Please claim task-1",
                "summary": "assign task-1",
            }
        )

        assert result.success is True
        assert result.data["summary"] == "assign task-1"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_empty_to(self, agent_team, t):
        """Test validation: empty 'to' field"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": "", "content": "Hello"})

        assert result.success is False
        assert "'to'" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_empty_content(self, agent_team, t):
        """Test validation: empty 'content' field"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": "member2", "content": ""})

        assert result.success is False
        assert "'content'" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_member_not_found(self, agent_team, t):
        """Test validation: target member does not exist"""
        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": "nonexistent", "content": "Hello"})

        assert result.success is False
        assert "not found" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_all_success(self, agent_team, t, sample_agent_card):
        """Multicast to a strict subset of members returns success with all delivered"""
        # Spawn a third member so ["m1", "m2"] stays a strict subset of the
        # roster — a multicast covering every other member is rejected.
        for name in ("m1", "m2", "m3"):
            await agent_team.spawn_member(
                member_name=name,
                display_name=name.upper(),
                agent_card=sample_agent_card,
            )

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["m1", "m2"], "content": "Hello"})

        assert result.success is True
        assert result.data["type"] == "multicast"
        assert result.data["delivered"] == ["m1", "m2"]
        assert result.data["failed"] == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_partial_failure(
            self,
            agent_team,
            t,
            sample_agent_card,
    ):
        """Strict success: any failure flips overall success to False, delivered still listed"""
        await agent_team.spawn_member(
            member_name="m1",
            display_name="M1",
            agent_card=sample_agent_card,
        )

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["m1", "ghost"], "content": "Hello"})

        assert result.success is False
        assert "Multicast partially failed" in result.error
        assert result.data["delivered"] == ["m1"]
        assert len(result.data["failed"]) == 1
        assert result.data["failed"][0]["to"] == "ghost"
        assert "not found" in result.data["failed"][0]["reason"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_all_fail(self, agent_team, t):
        """All targets unknown -> success=False, delivered empty"""
        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["ghost1", "ghost2"], "content": "Hi"})

        assert result.success is False
        assert result.data["delivered"] == []
        assert len(result.data["failed"]) == 2

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_dedup_preserves_order(
            self,
            agent_team,
            t,
            sample_agent_card,
    ):
        """Duplicate names are removed while preserving first-seen order"""
        # m3 keeps the deduped ["m1", "m2"] a strict subset of the roster.
        for name in ("m1", "m2", "m3"):
            await agent_team.spawn_member(
                member_name=name,
                display_name=name.upper(),
                agent_card=sample_agent_card,
            )

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["m1", "m1", "m2"], "content": "Hi"})

        assert result.success is True
        assert result.data["delivered"] == ["m1", "m2"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_rejects_wildcard(self, agent_team, t):
        """Mixing '*' inside a multicast list is rejected"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": ["m1", "*"], "content": "Hi"})

        assert result.success is False
        assert "broadcast" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_rejects_user(self, agent_team, t):
        """Mixing 'user' inside a multicast list is rejected"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": ["m1", "user"], "content": "Hi"})

        assert result.success is False
        assert "user" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_empty_list(self, agent_team, t):
        """Empty list rejected"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": [], "content": "Hi"})

        assert result.success is False
        assert "at least one" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_send_to_shutdown_member_rejected(self, agent_team, t, sample_agent_card):
        """a direct message to a SHUTDOWN member fails loudly.

        Pre-fix the write went to the mailbox and the tool reported success —
        a dead letter nobody would ever read, while the leader planned around
        a reply that could never come. Spawn-on-delivery cannot revive it
        (the startup CAS only covers UNSTARTED→STARTING)."""
        await agent_team.spawn_member(
            member_name="m1",
            display_name="M1",
            agent_card=sample_agent_card,
        )
        # UNSTARTED→SHUTDOWN 是状态机合法迁移；断言落库钉住前置条件。
        assert await agent_team.db.member.update_member_status(
            "m1", agent_team.team_name, MemberStatus.SHUTDOWN.value
        ) is True

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": "m1", "content": "Hello"})

        assert result.success is False
        assert "SHUTDOWN" in result.error
        # 拒绝文案引导改派而非新建（predefined 模式没有 spawn_teammate）
        assert "改派" in result.error
        # 死信不得落邮箱
        unread = await agent_team.db.message.get_messages(
            agent_team.team_name, "m1", unread_only=True
        )
        assert unread == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_multicast_shutdown_member_failed_others_delivered(
            self, agent_team, t, sample_agent_card
    ):
        """multicast splits SHUTDOWN targets into failed, keeps the rest delivered."""
        for name in ("m1", "m2", "m3"):
            await agent_team.spawn_member(
                member_name=name,
                display_name=name.upper(),
                agent_card=sample_agent_card,
            )
        assert await agent_team.db.member.update_member_status(
            "m2", agent_team.team_name, MemberStatus.SHUTDOWN.value
        ) is True

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["m1", "m2"], "content": "Hi"})

        assert result.success is False
        assert result.data["delivered"] == ["m1"]
        assert len(result.data["failed"]) == 1
        assert result.data["failed"][0]["to"] == "m2"
        assert "SHUTDOWN" in result.data["failed"][0]["reason"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_send_to_shutdown_requested_member_still_delivered(
            self, agent_team, t, sample_agent_card
    ):
        """boundary: SHUTDOWN_REQUESTED (on the way out) must still be
        deliverable — delivery stops only at terminal SHUTDOWN, or the
        shutdown notice itself could never reach the member."""
        await agent_team.spawn_member(
            member_name="m1",
            display_name="M1",
            agent_card=sample_agent_card,
            # UNSTARTED→SHUTDOWN_REQUESTED 不在状态机迁移表内（CAS 静默丢弃），
            # 必须以合法前驱 READY 落行。
            status=MemberStatus.READY,
        )
        assert await agent_team.db.member.update_member_status(
            "m1", agent_team.team_name, MemberStatus.SHUTDOWN_REQUESTED.value
        ) is True
        # 钉住前置：本用例守护的是「请求中仍可投递」边界，前置没落库则断言恒真。
        assert await agent_team.get_member_status("m1") == MemberStatus.SHUTDOWN_REQUESTED.value

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": "m1", "content": "Hello"})

        assert result.success is True
        assert result.data["to"] == "m1"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_single_element_does_not_degrade(
            self,
            agent_team,
            t,
            sample_agent_card,
    ):
        """Single-element list still returns type=multicast (no auto-degrade)"""
        # m2 keeps ["m1"] a strict subset — a single-element multicast that
        # covers the whole roster would be rejected, not degraded.
        for name in ("m1", "m2"):
            await agent_team.spawn_member(
                member_name=name,
                display_name=name.upper(),
                agent_card=sample_agent_card,
            )

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["m1"], "content": "Hi"})

        assert result.success is True
        assert result.data["type"] == "multicast"
        assert result.data["delivered"] == ["m1"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_skips_blank_entries(
            self,
            agent_team,
            t,
            sample_agent_card,
    ):
        """Blank/whitespace entries are dropped before validation"""
        # m2 keeps the cleaned ["m1"] a strict subset of the roster.
        for name in ("m1", "m2"):
            await agent_team.spawn_member(
                member_name=name,
                display_name=name.upper(),
                agent_card=sample_agent_card,
            )

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["m1", "  ", ""], "content": "Hi"})

        assert result.success is True
        assert result.data["delivered"] == ["m1"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_multicast_rejects_full_roster(
            self,
            agent_team,
            t,
            sample_agent_card,
    ):
        """Multicast covering every other member is rejected — must broadcast"""
        for name in ("m1", "m2"):
            await agent_team.spawn_member(
                member_name=name,
                display_name=name.upper(),
                agent_card=sample_agent_card,
            )

        tool = SendMessageTool(agent_team.message_manager, t, team=agent_team)
        result = await tool.invoke({"to": ["m1", "m2"], "content": "Hi"})

        assert result.success is False
        assert "broadcast" in result.error
        assert result.data is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_invalid_to_type(self, agent_team, t):
        """Non-string non-list 'to' is rejected"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": 123, "content": "Hi"})

        assert result.success is False
        assert "string" in result.error

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_invoke_string_path_unchanged(self, agent_team, t):
        """Sanity: passing 'to' as string still goes through point-to-point path"""
        tool = SendMessageTool(agent_team.message_manager, t)
        result = await tool.invoke({"to": "m1", "content": "Hi"})

        assert result.success is True
        assert result.data["type"] == "message"
        assert result.data["to"] == "m1"

    @pytest.mark.level1
    def test_send_message_map_result_multicast_success(self, agent_team, t):
        """map_result renders multicast success with sender, delivered list and count"""
        tool = SendMessageTool(agent_team.message_manager, t)
        output = ToolOutput(
            success=True,
            data={
                "type": "multicast",
                "from": "leader",
                "delivered": ["m1", "m2"],
                "failed": [],
                "summary": None,
            },
        )
        text = tool.map_result(output)
        assert "Multicast sent from leader" in text
        assert "m1, m2" in text
        assert "(2 delivered)" in text

    @pytest.mark.level1
    def test_send_message_map_result_multicast_partial(self, agent_team, t):
        """map_result on failure carries delivered + failed details"""
        tool = SendMessageTool(agent_team.message_manager, t)
        output = ToolOutput(
            success=False,
            error="Multicast partially failed: 1/2 target(s) failed",
            data={
                "type": "multicast",
                "from": "leader",
                "delivered": ["m1"],
                "failed": [{"to": "m2", "reason": "Member 'm2' not found"}],
                "summary": None,
            },
        )
        text = tool.map_result(output)
        assert "partially failed" in text
        assert "delivered: m1" in text
        assert "m2 — Member 'm2' not found" in text


# ========== Skipped Tests (tools temporarily removed) ==========


@pytest.mark.skip(reason="tool removed, functionality in TaskCreateTool")
class TestAddTaskTool:
    """Test AddTaskTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool removed, functionality in TaskCreateTool")
class TestAddBatchTasksTool:
    """Test AddBatchTasksTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool removed, functionality in TaskCreateTool")
class TestAddTaskWithPriorityTool:
    """Test AddTaskWithPriorityTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool removed, functionality in TaskCreateTool")
class TestAddTaskAsTopPriorityTool:
    """Test AddTaskAsTopPriorityTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool removed, functionality in UpdateTaskTool")
class TestCancelTaskTool:
    """Test CancelTaskTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool removed, functionality in UpdateTaskTool")
class TestCancelAllTasksTool:
    """Test CancelAllTasksTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool temporarily removed, functionality merged into ViewTaskToolV2.get")
class TestGetTaskTool:
    """Test GetTaskTool (removed - merged into ViewTaskToolV2)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool temporarily removed, functionality merged into ViewTaskToolV2.list")
class TestListTasksTool:
    """Test ListTasksTool (removed - merged into ViewTaskToolV2)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool temporarily removed, functionality merged into ViewTaskToolV2.claimable")
class TestGetClaimableTasksTool:
    """Test GetClaimableTasksTool (removed - merged into ViewTaskToolV2)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool removed, functionality in UpdateTaskTool")
class TestUpdateTaskToolLegacy:
    """Test UpdateTaskTool legacy (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool temporarily removed")
class TestGetTeamInfoTool:
    """Test GetTeamInfoTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool temporarily removed")
class TestGetMemberTool:
    """Test GetMemberTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool temporarily removed")
class TestGetMessagesTool:
    """Test GetMessagesTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


@pytest.mark.skip(reason="tool temporarily removed")
class TestMarkMessageReadTool:
    """Test MarkMessageReadTool (removed)"""

    @pytest.mark.level1
    def test_placeholder(self):
        pass


class TestTranslator:
    """Test the i18n translator closure returned by make_translator()."""

    @pytest.mark.level1
    def test_desc_from_markdown_is_returned(self):
        """When a <lang>/<tool>.md exists, it is used for _desc."""
        translate = make_translator("cn")

        desc = translate("build_team")
        assert "build_team" in desc or "组建" in desc

    @pytest.mark.level1
    def test_param_keys_return_strings_dict_entries(self):
        """Non-_desc keys are resolved from the in-module STRINGS dict."""
        translate = make_translator("cn")

        value = translate("send_message", "summary")
        assert value == "5-10 词摘要，用于消息预览和日志"

    @pytest.mark.level1
    def test_missing_desc_raises_file_not_found(self):
        """Unknown tool: no markdown and no STRINGS entry → FileNotFoundError.

        Protects against silent KeyError if a descs/<lang>/<tool>.md
        is deleted or mis-named.
        """
        translate = make_translator("cn")

        with pytest.raises(FileNotFoundError) as excinfo:
            translate("nonexistent_tool_for_translator_test")

        msg = str(excinfo.value)
        assert "nonexistent_tool_for_translator_test" in msg
        assert "cn" in msg


# ========== Team rails are provider-built fresh each cycle (never cached) ==========


class _FakeCtx:
    """Minimal build-context stand-in: context_field attrs + an extras dict."""

    def __init__(self, extras, *, role="leader", member_name="leader1", language="cn"):
        self.extras = extras
        self.role = role
        self.member_name = member_name
        self.language = language


class _FakeAgentCard:
    def __init__(self, agent_id: str):
        self.id = agent_id


class _FakeAgent:
    """Minimal agent exposing a fresh AbilityManager, as a native rebuild does."""

    def __init__(self, agent_id: str):
        from openjiuwen.core.single_agent.ability_manager import AbilityManager

        self.card = _FakeAgentCard(agent_id)
        self.ability_manager = AbilityManager(owner_id=agent_id)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_team_tool_factory_mints_fresh_rail_and_binds_each_agent(agent_team):
    """The team.tool factory is not cached: each call builds a fresh rail, and
    each rail's init binds team tools onto its own agent's ability_manager.

    This is the regression guard for the send_message-not-found crash, where a
    cached rail skipped re-binding onto the second cycle's fresh ability_manager.
    """
    from openjiuwen.agent_teams.rails.elements import build_team_tool_rail
    from openjiuwen.agent_teams.rails.team_context import inject_team_handles
    from openjiuwen.core.runner import Runner

    extras: dict = {}
    inject_team_handles(extras, team_backend=agent_team)
    ctx = _FakeCtx(extras)

    rail_cycle1 = build_team_tool_rail({}, ctx)
    rail_cycle2 = build_team_tool_rail({}, ctx)
    assert rail_cycle1 is not rail_cycle2  # provider-built fresh, never cached

    await Runner.start()
    agent1 = _FakeAgent("leader1_cycle1")
    agent2 = _FakeAgent("leader1_cycle2")
    try:
        rail_cycle1.init(agent1)
        rail_cycle2.init(agent2)
        assert agent1.ability_manager.get("send_message") is not None
        assert agent2.ability_manager.get("send_message") is not None
    finally:
        rail_cycle1.uninit(agent1)
        rail_cycle2.uninit(agent2)
        await Runner.stop()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reliability_factory_reuses_injected_components_across_cycles(agent_team):
    """The reliability factory builds a fresh rail per cycle but wraps the same
    injected (stateful) components, so detector windows survive native rebuilds.
    """
    from openjiuwen.agent_teams.reliability.config import ReliabilityConfig
    from openjiuwen.agent_teams.reliability.factory import build_reliability_components
    from openjiuwen.agent_teams.rails.elements import build_team_reliability_rail
    from openjiuwen.agent_teams.rails.team_context import inject_team_handles

    cfg = ReliabilityConfig()
    components = build_reliability_components(
        cfg,
        member_name="leader1",
        messager=None,
        team_name="test_team",
        sender_id="leader1",
        is_leader=True,
    )
    extras: dict = {}
    inject_team_handles(extras, team_backend=agent_team, reliability_components=components)
    ctx = _FakeCtx(extras)
    params = {
        "reliability_cfg": cfg.model_dump(),
        "team_name": "test_team",
        "sender_id": "leader1",
        "is_leader": True,
    }

    rail_cycle1 = build_team_reliability_rail(params, ctx)
    rail_cycle2 = build_team_reliability_rail(params, ctx)
    assert rail_cycle1 is not rail_cycle2  # fresh rail each cycle
    # ...wrapping the one reused stateful core.
    assert rail_cycle1._monitor is rail_cycle2._monitor
    assert rail_cycle1._monitor is components.monitor


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_task_rejects_assign_to_member_with_active_claim(agent_team, t, sample_agent_card, db):
    """One active claim per member: assigning a second task to a member who
    already holds a CLAIMED task is refused, leaving both tasks untouched."""
    await db.member.create_member(
        member_name="dev-1",
        team_name="test_team",
        display_name="dev-1",
        agent_card=sample_agent_card.model_dump_json(),
        status=MemberStatus.READY,
    )
    task_a = await agent_team.task_manager.add(title="A", content="c")
    task_b = await agent_team.task_manager.add(title="B", content="c")
    await db.task.claim_task(task_a.task_id, "dev-1")

    tool = UpdateTaskTool(agent_team, t)
    result = await tool.invoke({"task_id": task_b.task_id, "assignee": "dev-1"})

    assert result.success is False
    assert task_a.task_id in result.error
    # task_b stays unassigned; task_a still held by dev-1.
    assert (await agent_team.task_manager.get(task_b.task_id)).assignee is None
    assert (await agent_team.task_manager.get(task_a.task_id)).assignee == "dev-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_claim_task_rejects_second_concurrent_claim(agent_team, t, sample_agent_card, db):
    """A teammate holding a CLAIMED task cannot claim a second one."""
    await db.member.create_member(
        member_name="leader1",
        team_name="test_team",
        display_name="leader1",
        agent_card=sample_agent_card.model_dump_json(),
        status=MemberStatus.READY,
    )
    task_a = await agent_team.task_manager.add(title="A", content="c")
    task_b = await agent_team.task_manager.add(title="B", content="c")
    await db.task.claim_task(task_a.task_id, "leader1")

    tool = ClaimTaskTool(agent_team.task_manager, t)
    result = await tool.invoke({"task_id": task_b.task_id, "status": "claimed"})

    assert result.success is False
    assert task_a.task_id in result.error
    assert (await agent_team.task_manager.get(task_b.task_id)).status == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level1
async def test_cancel_claimed_task_does_not_cancel_member(agent_team, t, sample_agent_card, db):
    """Cancelling a claimed task no longer force-cancels its member; the member
    is steered off via a targeted TASK_CANCELLED event instead."""
    await db.member.create_member(
        member_name="dev-1",
        team_name="test_team",
        display_name="dev-1",
        agent_card=sample_agent_card.model_dump_json(),
        status=MemberStatus.READY,
    )
    task = await agent_team.task_manager.add(title="Task", content="Content")
    await db.task.claim_task(task.task_id, "dev-1")
    agent_team.cancel_member = AsyncMock()

    tool = UpdateTaskTool(agent_team, t)
    result = await tool.invoke({"task_id": task.task_id, "status": "cancelled"})

    assert result.success is True
    agent_team.cancel_member.assert_not_awaited()
    cancelled = [
        call.kwargs["message"]
        for call in agent_team.messager.publish.call_args_list
        if call.kwargs.get("message") is not None and call.kwargs["message"].event_type == TeamEvent.TASK_CANCELLED
    ]
    assert any(m.payload["member_name"] == "dev-1" for m in cancelled)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_edit_claimed_task_keeps_claim_without_cancel_member(agent_team, t, sample_agent_card, db):
    """Editing a claimed task's content keeps it claimed by the same member
    (no reset, no member-wide cancel); the member is told to re-read via a
    targeted TASK_UPDATED event."""
    await db.member.create_member(
        member_name="dev-1",
        team_name="test_team",
        display_name="dev-1",
        agent_card=sample_agent_card.model_dump_json(),
        status=MemberStatus.READY,
    )
    task = await agent_team.task_manager.add(title="Task", content="old")
    await db.task.claim_task(task.task_id, "dev-1")
    agent_team.cancel_member = AsyncMock()

    tool = UpdateTaskTool(agent_team, t)
    result = await tool.invoke({"task_id": task.task_id, "content": "new content"})

    assert result.success is True
    agent_team.cancel_member.assert_not_awaited()
    updated = await agent_team.task_manager.get(task.task_id)
    assert updated.status == TaskStatus.IN_PROGRESS.value
    assert updated.assignee == "dev-1"
    assert updated.content == "new content"
    events = [
        call.kwargs["message"]
        for call in agent_team.messager.publish.call_args_list
        if call.kwargs.get("message") is not None and call.kwargs["message"].event_type == TeamEvent.TASK_UPDATED
    ]
    assert any(m.payload["member_name"] == "dev-1" for m in events)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_edit_human_locked_task_is_refused(agent_team, t, sample_agent_card, db):
    """A task held by a human still on the team is leader-immutable — editing its
    content is refused, same lock as cancel / reassign.

    The member is created with a real ``human_agent`` role rather than stubbing
    the backend probe, so the lock resolves through the DB exactly as it does in
    production (role + not-departed status).
    """
    await db.member.create_member(
        member_name="human-1",
        team_name="test_team",
        display_name="human-1",
        agent_card=sample_agent_card.model_dump_json(),
        status=MemberStatus.READY,
        role=TeamRole.HUMAN_AGENT.value,
    )
    task = await agent_team.task_manager.add(title="Task", content="old")
    await db.task.claim_task(task.task_id, "human-1")

    tool = UpdateTaskTool(agent_team, t)
    result = await tool.invoke({"task_id": task.task_id, "content": "new content"})

    assert result.success is False
    assert task.task_id in (result.error or "")
    # Content unchanged since the edit was refused.
    assert (await agent_team.task_manager.get(task.task_id)).content == "old"
