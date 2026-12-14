# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Repeat-tool notice/steering must report both member_name and tool_name."""
from __future__ import annotations

from openjiuwen.harness.agent_ras.models import Anomaly, AnomalyKind, Severity
from openjiuwen.harness.agent_ras.recovery.robustness_prompt import (
    _repeat_tool_fields,
    critical_text_for,
    recovery_steering_on_abnormal,
    steer_text_for,
    user_warning_text_for,
)
from openjiuwen.harness.agent_ras.recovery.state import PendingRecovery


def _generic_anomaly(
    *,
    member_name: str = "main_agent",
    tool_name: str | None = "read_file",
    summary: str = "repeat_tool_call on read_file",
    count: int = 5,
) -> Anomaly:
    evidence: dict = {
        "detector_kind": "generic_repeat",
        "msg_key": "generic_repeat",
        "count": count,
        "tool_arguments": '{"file_path": "/tmp/cb_test.txt"}',
    }
    if tool_name is not None:
        evidence["tool_name"] = tool_name
    return Anomaly(
        detector="repeat_tool_call",
        kind=AnomalyKind.REPEAT_TOOL_CALL,
        severity=Severity.LOW,
        member_name=member_name,
        summary=summary,
        evidence=evidence,
    )


class TestRepeatToolFields:
    def test_fields_include_member_and_tool(self):
        fields = _repeat_tool_fields(_generic_anomaly())
        assert fields["member_name"] == "main_agent"
        assert fields["tool_name"] == "read_file"
        assert fields["count"] == 5

    def test_fields_fallback_from_summary_when_evidence_missing_tool(self):
        anomaly = _generic_anomaly(tool_name=None, summary="repeat_tool_call on read_file")
        fields = _repeat_tool_fields(anomaly)
        assert fields["member_name"] == "main_agent"
        assert fields["tool_name"] == "read_file"


class TestRepeatToolPromptRender:
    def test_user_notice_reports_both(self):
        text = user_warning_text_for(_generic_anomaly(), locale="cn")
        assert text is not None
        assert "main_agent" in text
        assert "read_file" in text
        assert "5" in text
        assert "成员" not in text
        # must not pretend the agent name is the tool alone
        assert "工具 main_agent 已重复调用" not in text

    def test_steering_reports_both(self):
        text = steer_text_for(_generic_anomaly(), locale="cn")
        assert text is not None
        assert "- Agent：main_agent" in text
        assert "- 工具：read_file" in text
        assert "main_agent" in text
        assert "read_file" in text
        assert "成员" not in text

    def test_en_user_notice_reports_both(self):
        text = user_warning_text_for(_generic_anomaly(), locale="en")
        assert text is not None
        assert "main_agent" in text
        assert "read_file" in text


def _anomaly_with_msg_key(msg_key: str, *, severity: Severity = Severity.LOW) -> Anomaly:
    evidence: dict = {
        "detector_kind": msg_key,
        "msg_key": msg_key,
        "count": 10,
        "tool_name": "edit_file",
        "tool_arguments": '{"file_path": "/a.html"}',
    }
    return Anomaly(
        detector="repeat_tool_call",
        kind=AnomalyKind.REPEAT_TOOL_CALL,
        severity=severity,
        member_name="main_agent",
        summary="repeat_tool_call on edit_file",
        evidence=evidence,
    )


class TestFailureRepeatCriticalRender:
    def test_registered_tool_critical_has_no_unknown_wording(self):
        text = critical_text_for(
            _anomaly_with_msg_key("tool_failure_repeat", severity=Severity.CRITICAL),
            locale="cn",
        )
        assert text == "main_agent 的工具 edit_file 已连续 10 次调用失败，停止重试"

    def test_unknown_tool_critical_keeps_legacy_wording(self):
        text = critical_text_for(
            _anomaly_with_msg_key("unknown_tool_repeat", severity=Severity.CRITICAL),
            locale="cn",
        )
        assert text == "main_agent 的未知工具 edit_file 连续调用 10 次，停止重试"

    def test_en_registered_tool_critical(self):
        text = critical_text_for(
            _anomaly_with_msg_key("tool_failure_repeat", severity=Severity.CRITICAL),
            locale="en",
        )
        assert "main_agent" in text
        assert "edit_file" in text
        assert "unknown" not in text

    def test_registered_tool_critical_appends_last_error(self):
        anomaly = _anomaly_with_msg_key(
            "tool_failure_repeat", severity=Severity.CRITICAL,
        )
        anomaly.evidence["last_error"] = "'ls' 不是内部或外部命令"
        text = critical_text_for(anomaly, locale="cn")
        assert text.startswith(
            "main_agent 的工具 edit_file 已连续 10 次调用失败，停止重试"
        )
        assert "最后一次错误：'ls' 不是内部或外部命令" in text

    def test_critical_last_error_absent_keeps_exact_wording(self):
        # 无 last_error（旧 anomaly / 其它检测器）时不追加任何后缀。
        text = critical_text_for(
            _anomaly_with_msg_key("tool_failure_repeat", severity=Severity.CRITICAL),
            locale="cn",
        )
        assert "最后一次错误" not in text

    def test_en_registered_tool_critical_localizes_last_error(self):
        # 后缀是双语文案入口的一部分：en 会话不能拼出中文分号与中文标签。
        anomaly = _anomaly_with_msg_key(
            "tool_failure_repeat", severity=Severity.CRITICAL,
        )
        anomaly.evidence["last_error"] = "'ls' is not recognized"
        text = critical_text_for(anomaly, locale="en")
        assert text.endswith("; last error: 'ls' is not recognized")
        assert "最后一次错误" not in text
        assert "；" not in text


class TestRecoverableRepeatRender:
    def test_user_notice_reports_precondition(self):
        text = user_warning_text_for(
            _anomaly_with_msg_key("recoverable_error_repeat_warning"),
            locale="cn",
        )
        assert text is not None
        assert "main_agent" in text
        assert "edit_file" in text
        assert "前置条件" in text

    def test_steering_mentions_read_file(self):
        text = steer_text_for(
            _anomaly_with_msg_key("recoverable_error_repeat_warning"),
            locale="cn",
        )
        assert text is not None
        assert "- Agent：main_agent" in text
        assert "- 工具：edit_file" in text
        assert "read_file" in text
        assert "write_file" in text

    def test_critical_reports_precondition(self):
        text = critical_text_for(
            _anomaly_with_msg_key("recoverable_error_repeat", severity=Severity.CRITICAL),
            locale="cn",
        )
        assert "main_agent" in text
        assert "edit_file" in text
        assert "前置条件" in text
        assert "未知工具" not in text

    def test_en_steering_mentions_read_file(self):
        text = steer_text_for(
            _anomaly_with_msg_key("recoverable_error_repeat_warning"),
            locale="en",
        )
        assert text is not None
        assert "read_file" in text
        assert "main_agent" in text


def _text_rep_pending() -> PendingRecovery:
    return PendingRecovery(
        source="text_repetition",
        recovery_profile="thinking_loop_text_rep",
        chunk_type="llm_output",
        mode="suffix_cycle",
        count=4,
        start_pos=96,
        extra={"threshold": 4},
    )


class TestRecoverySteeringTodoSummary:
    """④: recovery steering carries a compact task-state section."""

    def test_text_rep_steering_appends_todo_summary(self):
        summary = "- [已完成] 分析日志\n- [待办] 输出结论"
        text = recovery_steering_on_abnormal(
            _text_rep_pending(), locale="cn", todo_summary=summary,
        )
        assert "任务状态" in text
        assert "[已完成] 分析日志" in text
        assert "[待办] 输出结论" in text
        assert "勿复述已完成内容" in text

    def test_text_rep_steering_without_summary_keeps_template(self):
        text = recovery_steering_on_abnormal(_text_rep_pending(), locale="cn")
        assert "任务状态" not in text

    def test_blank_summary_is_ignored(self):
        text = recovery_steering_on_abnormal(
            _text_rep_pending(), locale="cn", todo_summary="  \n  ",
        )
        assert "任务状态" not in text

    def test_en_locale_uses_en_header(self):
        text = recovery_steering_on_abnormal(
            _text_rep_pending(),
            locale="en",
            todo_summary="- [pending] summarize results",
        )
        assert "Task state" in text
        assert "[pending] summarize results" in text

    def test_plan_exec_steering_appends_material_guidance_and_todo(self):
        # bf337187：plan_exec steering 附加素材使用指引（勿重新抓取/复述）
        # 与任务状态摘要，防止恢复后模型为找回已有素材烧掉续跑窗口。
        pending = PendingRecovery(
            source="plan_execution_loop_lock",
            recovery_profile="thinking_loop_plan_exec",
            chunk_type="llm_reasoning",
            mode="plan_execution_loop_lock",
            extra={"channel": "plan_execution"},
        )
        text = recovery_steering_on_abnormal(
            pending, locale="cn", todo_summary="- [待办] 输出下一章",
        )
        assert "素材使用" in text
        assert "已在上下文中" in text
        assert "禁止重新抓取" in text
        assert "任务状态" in text
        assert "[待办] 输出下一章" in text

    def test_plan_exec_steering_without_todo_keeps_material_guidance(self):
        pending = PendingRecovery(
            source="plan_execution_loop_lock",
            recovery_profile="thinking_loop_plan_exec",
            chunk_type="llm_reasoning",
            mode="plan_execution_loop_lock",
            extra={"channel": "plan_execution"},
        )
        text = recovery_steering_on_abnormal(pending, locale="cn")
        assert "素材使用" in text
        assert "任务状态" not in text

    def test_plan_exec_steering_en_locale_material_guidance(self):
        pending = PendingRecovery(
            source="plan_execution_loop_lock",
            recovery_profile="thinking_loop_plan_exec",
            chunk_type="llm_reasoning",
            mode="plan_execution_loop_lock",
            extra={"channel": "plan_execution"},
        )
        text = recovery_steering_on_abnormal(pending, locale="en")
        assert "Use existing material" in text
        assert "Do NOT re-fetch" in text
