# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recovery operations: user-visible notice stream contract."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.harness.agent_ras.recovery.operations import (
    apply_recovery_abnormal,
    emit_user_notice,
)
from openjiuwen.harness.agent_ras.recovery.state import PendingRecovery


class TestEmitUserNotice:
    @pytest.mark.asyncio
    async def test_writes_system_notice_with_string_content(self) -> None:
        session = MagicMock()
        session.write_stream = AsyncMock()
        ctx = MagicMock(session=session)

        await emit_user_notice(ctx, "检测到思考循环异常，已执行恢复操作")

        session.write_stream.assert_awaited_once()
        chunk = session.write_stream.await_args.args[0]
        assert chunk.type == "system_notice"
        assert chunk.index == -1
        assert chunk.payload == {
            "content": "检测到思考循环异常，已执行恢复操作",
        }

    @pytest.mark.asyncio
    async def test_strips_notice_text_no_emoji_prefix(self) -> None:
        session = MagicMock()
        session.write_stream = AsyncMock()
        ctx = MagicMock(session=session)

        # 展示层（web warning 条 / office 归一化）负责 ⚠️ 前缀，这里只传原文。
        await emit_user_notice(ctx, "  \n检测到思考循环异常，已执行恢复操作\n\n")

        chunk = session.write_stream.await_args.args[0]
        assert chunk.type == "system_notice"
        assert chunk.payload == {
            "content": "检测到思考循环异常，已执行恢复操作",
        }

    @pytest.mark.asyncio
    async def test_noop_when_session_missing(self) -> None:
        ctx = MagicMock(session=None)
        await emit_user_notice(ctx, "hello")

    @pytest.mark.asyncio
    async def test_swallows_write_stream_errors(self) -> None:
        session = MagicMock()
        session.write_stream = AsyncMock(side_effect=RuntimeError("stream closed"))
        ctx = MagicMock(session=session)

        await emit_user_notice(ctx, "hello")


def _pending() -> PendingRecovery:
    return PendingRecovery(
        source="text_repetition",
        recovery_profile="thinking_loop_text_rep",
        chunk_type="llm_output",
        mode="suffix_cycle",
        count=4,
        start_pos=96,
        extra={"threshold": 4},
    )


class TestApplyRecoveryAbnormalTodoBrief:
    """④: abnormal recovery steering injects the compact todo state."""

    def _ctx(self, snapshot):
        session = MagicMock()
        if snapshot is not None:
            session.get_state = MagicMock(return_value=snapshot)
        else:
            session.get_state = MagicMock(side_effect=RuntimeError("state down"))
        return MagicMock(session=session)

    @pytest.mark.asyncio
    async def test_steering_contains_todo_summary(self):
        todos = [
            {"id": "t1", "content": "分析日志", "status": "completed"},
            {"id": "t2", "content": "输出结论", "status": "in_progress"},
            {"id": "t3", "content": "归档报告", "status": "pending"},
        ]
        content = json.dumps({"plan_id": "p1", "revision": 3, "todos": todos})
        ctx = self._ctx({"exists": True, "content": content})

        notice, applied = await apply_recovery_abnormal(
            ctx, _pending(), locale="cn",
        )

        ctx.push_steering.assert_called_once()
        steering = ctx.push_steering.call_args.args[0]
        assert "任务状态" in steering
        assert "[已完成] 分析日志" in steering
        assert "[进行中] 输出结论" in steering
        assert "[待办] 归档报告" in steering
        assert notice
        assert applied is True

    @pytest.mark.asyncio
    async def test_missing_snapshot_omits_state_section(self):
        ctx = self._ctx({"exists": False, "content": ""})
        _, applied = await apply_recovery_abnormal(ctx, _pending(), locale="cn")
        assert applied is True
        steering = ctx.push_steering.call_args.args[0]
        assert "任务状态" not in steering

    @pytest.mark.asyncio
    async def test_state_read_failure_is_swallowed(self):
        ctx = self._ctx(None)
        _, applied = await apply_recovery_abnormal(ctx, _pending(), locale="cn")
        assert applied is True
        steering = ctx.push_steering.call_args.args[0]
        assert "任务状态" not in steering

    @pytest.mark.asyncio
    async def test_legacy_list_todo_format_supported(self):
        content = json.dumps([
            {"id": "a", "content": "检查磁盘", "status": "completed"},
        ])
        ctx = self._ctx({"exists": True, "content": content})
        _, applied = await apply_recovery_abnormal(ctx, _pending(), locale="en")
        assert applied is True
        steering = ctx.push_steering.call_args.args[0]
        assert "[done] 检查磁盘" in steering
