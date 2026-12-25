# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Soft-stop partial tail truncation and exhausted-turn summary (fixes ④/⑤).

Agent RAS tags its stream-abort Termination with the repetition's
``start_pos``/``chunk_type``/``scanned_text``: ``start_pos`` is an offset
inside ``scanned_text`` — the detector's rolling window, i.e. the tail
suffix of this call's accumulated stream text. The partial written back to
the model context aligns that window against the end of the matching field,
converts the offset to an absolute position, and keeps the productive head
while dropping the repeated tail. Missing or invalid evidence (older rails,
non-RAS terminations) or an unalignable window leaves the partial untouched.

When soft-stop recovery is exhausted, the failing turn's output keeps the
legacy error contract but appends a compact partial-result summary (todo
progress + recent tool artifacts) so the user can pick up where the run
stopped.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import Termination
from openjiuwen.core.foundation.llm import AssistantMessage, ToolMessage
from openjiuwen.core.single_agent.agents.react_agent import (
    _soft_stop_max_continues,
    _soft_stop_partial_result_summary,
    _truncate_soft_stop_tail,
)


def _termination(details):
    return Termination(
        StatusCode.CALLBACK_EXECUTION_ABORTED,
        msg="Agent RAS stream abort: thinking-loop",
        details=details,
    )


def _message(content: str = "x" * 200, reasoning: str = "y" * 200):
    return AssistantMessage(content=content, reasoning_content=reasoning)


class TestTruncateSoftStopTail:
    def test_truncates_output_content_head_kept(self):
        # Short stream: the window still holds the full text, so the
        # window-relative offset equals the absolute offset.
        msg = _message()
        exc = _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 50,
            "chunk_type": "llm_output",
            "scanned_text": "x" * 200,
        })
        _truncate_soft_stop_tail(msg, exc)
        assert msg.content == "x" * 50
        assert msg.reasoning_content == "y" * 200

    def test_truncates_reasoning_head_kept(self):
        msg = _message()
        exc = _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 50,
            "chunk_type": "llm_reasoning",
            "scanned_text": "y" * 200,
        })
        _truncate_soft_stop_tail(msg, exc)
        assert msg.reasoning_content == "y" * 50
        assert msg.content == "x" * 200

    def test_no_evidence_leaves_partial_untouched(self):
        msg = _message()
        _truncate_soft_stop_tail(msg, _termination({"soft_stop_needs_continue": True}))
        assert msg.content == "x" * 200
        assert msg.reasoning_content == "y" * 200

    def test_plain_termination_untouched(self):
        # Termination without RAS details must never truncate.
        msg = _message()
        exc = Termination(
            StatusCode.CALLBACK_EXECUTION_ABORTED,
            msg="unrelated abort",
        )
        _truncate_soft_stop_tail(msg, exc)
        assert msg.content == "x" * 200
        assert msg.reasoning_content == "y" * 200

    def test_invalid_start_pos_values_untouched(self):
        for bad in (0, -3, "50", True, None):
            msg = _message()
            _truncate_soft_stop_tail(msg, _termination({
                "soft_stop_needs_continue": True,
                "start_pos": bad,
                "chunk_type": "llm_output",
            }))
            assert msg.content == "x" * 200, f"start_pos={bad!r} must not truncate"

    def test_start_pos_at_or_beyond_text_keeps_full(self):
        msg = _message()
        _truncate_soft_stop_tail(msg, _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 200,
            "chunk_type": "llm_output",
            "scanned_text": "x" * 200,
        }))
        assert msg.content == "x" * 200

    def test_window_offset_converted_to_absolute_position(self):
        # Long call: the detector window holds only the tail 2000 chars, so
        # start_pos is window-relative. The aligned absolute cut keeps the
        # 3900-char productive head instead of collapsing the partial to its
        # first 900 chars (the pre-alignment bug this pins down).
        head = "a" * 3000
        tail = "b" * 2000
        msg = AssistantMessage(content=head + tail, reasoning_content="y" * 200)
        _truncate_soft_stop_tail(msg, _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 900,
            "chunk_type": "llm_output",
            "scanned_text": tail,
        }))
        assert msg.content == head + "b" * 900
        assert msg.reasoning_content == "y" * 200

    def test_window_not_suffix_of_text_keeps_full(self):
        # Coordinate mismatch (window cannot be aligned against the
        # partial): skip truncation — a leftover tail is recoverable, a
        # lost head is not.
        msg = _message()
        _truncate_soft_stop_tail(msg, _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 50,
            "chunk_type": "llm_output",
            "scanned_text": "z" * 200,
        }))
        assert msg.content == "x" * 200

    def test_missing_scanned_text_keeps_full(self):
        # Regression pin for the safe flip: older rails bridge start_pos
        # only. Truncating on window-less coordinates would cut long
        # partials down to their head, so the window is mandatory.
        msg = _message()
        _truncate_soft_stop_tail(msg, _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 50,
            "chunk_type": "llm_output",
        }))
        assert msg.content == "x" * 200

    def test_abs_start_takes_priority_over_window_alignment(self):
        # L3 semantic hits carry an absolute offset (no usable chunk-local
        # position); truncate exactly there without aligning a window.
        head = "a" * 3000
        tail = "b" * 2000
        msg = AssistantMessage(content=head + tail, reasoning_content="y" * 200)
        _truncate_soft_stop_tail(msg, _termination({
            "soft_stop_needs_continue": True,
            "chunk_type": "llm_output",
            "abs_start": 2500,
        }))
        assert msg.content == "a" * 2500
        assert msg.reasoning_content == "y" * 200

    def test_zero_start_pos_with_trimmed_window_truncates(self):
        # start_pos=0 but the window is only the tail suffix → the absolute
        # repetition start is still > 0, so the productive head must be kept.
        head = "a" * 3000
        tail = "b" * 2000
        msg = AssistantMessage(content=head + tail, reasoning_content="y" * 200)
        _truncate_soft_stop_tail(msg, _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 0,
            "chunk_type": "llm_output",
            "scanned_text": tail,
        }))
        assert msg.content == head

    def test_abs_start_out_of_range_untouched(self):
        for bad in (-1, 0, 200, 201, "50", True):
            msg = _message()
            _truncate_soft_stop_tail(msg, _termination({
                "soft_stop_needs_continue": True,
                "chunk_type": "llm_output",
                "abs_start": bad,
            }))
            assert msg.content == "x" * 200, f"abs_start={bad!r} must not truncate"

    def test_unknown_chunk_type_untouched(self):
        msg = _message()
        _truncate_soft_stop_tail(msg, _termination({
            "soft_stop_needs_continue": True,
            "start_pos": 50,
            "chunk_type": "llm_toolcall",
        }))
        assert msg.content == "x" * 200
        assert msg.reasoning_content == "y" * 200


class TestLiteralRepeatCut:
    """Literal L1/L2 hits: verbatim copies before the detector window are
    trimmed as well, keeping only the first copy of the repeated block."""

    HEAD = "h" * 500
    BLOCK = "".join(f"line {i} of the repeated analysis block.\n" for i in range(12))

    def _cut(self, text, abs_start, literal=True, chunk_type="llm_output"):
        msg = AssistantMessage(content=text, reasoning_content=text)
        details = {
            "soft_stop_needs_continue": True,
            "chunk_type": chunk_type,
            "abs_start": abs_start,
        }
        if literal:
            details["literal_repeat"] = True
        _truncate_soft_stop_tail(msg, _termination(details))
        if chunk_type == "llm_reasoning":
            assert msg.content == text
            return msg.reasoning_content
        assert msg.reasoning_content == text
        return msg.content

    def test_keeps_first_copy_of_verbatim_repeat(self):
        text = self.HEAD + self.BLOCK * 5
        # The detector window only sees the last copy.
        abs_start = len(self.HEAD) + 4 * len(self.BLOCK)
        assert self._cut(text, abs_start) == self.HEAD + self.BLOCK

    def test_without_flag_only_the_window_tail_is_trimmed(self):
        text = self.HEAD + self.BLOCK * 5
        abs_start = len(self.HEAD) + 4 * len(self.BLOCK)
        assert self._cut(text, abs_start, literal=False) == self.HEAD + self.BLOCK * 4

    def test_similar_but_not_identical_text_keeps_window_cut(self):
        altered = self.BLOCK[:-1] + "x"
        text = self.HEAD + self.BLOCK + altered
        abs_start = len(self.HEAD) + len(self.BLOCK)
        assert self._cut(text, abs_start) == self.HEAD + self.BLOCK

    def test_probe_inside_block_resolves_to_block_start(self):
        part = "".join(f"same sentence number {i} repeated here.\n" for i in range(6))
        block = part + "middle section that differs.\n" + part + "tail.\n"
        text = self.HEAD + block * 3
        abs_start = len(self.HEAD) + 2 * len(block)
        assert self._cut(text, abs_start) == self.HEAD + block

    def test_reasoning_field_extended(self):
        text = self.HEAD + self.BLOCK * 3
        abs_start = len(self.HEAD) + 2 * len(self.BLOCK)
        assert self._cut(text, abs_start, chunk_type="llm_reasoning") == (
            self.HEAD + self.BLOCK
        )

    def test_repeat_from_text_start_keeps_single_copy(self):
        text = self.BLOCK * 4
        abs_start = 3 * len(self.BLOCK)
        assert self._cut(text, abs_start) == self.BLOCK

    def test_short_tail_after_cut_not_extended(self):
        # Less than a probe of repeated text after the cut: no evidence to
        # extend on, so the window cut stands.
        text = self.HEAD + self.BLOCK * 3
        abs_start = len(text) - 50
        assert self._cut(text, abs_start) == text[:abs_start]


class TestSoftStopPartialResultSummary:
    """⑤: the exhausted turn's output carries a partial-result summary."""

    def _session(self, todos=None, exists=True):
        session = MagicMock()
        content = json.dumps(todos) if todos is not None else ""
        session.get_state = MagicMock(
            return_value={"exists": exists, "content": content},
        )
        return session

    def test_summarizes_todo_progress(self):
        todos = [
            {"id": "t1", "content": "分析日志", "status": "completed"},
            {"id": "t2", "content": "输出结论", "status": "pending"},
        ]
        summary = _soft_stop_partial_result_summary(
            self._session(todos=todos), SimpleNamespace(get_messages=lambda: []),
        )
        assert "1/2 项已完成" in summary
        assert "分析日志" in summary
        assert "输出结论" not in summary

    def test_collects_recent_tool_artifacts(self):
        context = SimpleNamespace(get_messages=lambda: [
            AssistantMessage(content="done"),
            ToolMessage(
                content="已写入文件 d:\\report\\分析结果.md",
                tool_call_id="t1",
            ),
        ])
        summary = _soft_stop_partial_result_summary(
            self._session(exists=False), context,
        )
        assert "d:\\report\\分析结果.md" in summary

    def test_versioned_todo_format_supported(self):
        todos = {
            "plan_id": "p1",
            "revision": 2,
            "todos": [
                {"id": "t1", "content": "整理数据", "status": "completed"},
                {"id": "t2", "content": "撰写报告", "status": "in_progress"},
            ],
        }
        summary = _soft_stop_partial_result_summary(
            self._session(todos=todos), SimpleNamespace(get_messages=lambda: []),
        )
        assert "1/2 项已完成" in summary
        assert "整理数据" in summary

    def test_empty_when_no_progress(self):
        summary = _soft_stop_partial_result_summary(
            self._session(exists=False), SimpleNamespace(get_messages=lambda: []),
        )
        assert summary == ""

    def test_session_state_failure_swallowed(self):
        session = MagicMock()
        session.get_state = MagicMock(side_effect=RuntimeError("state down"))
        summary = _soft_stop_partial_result_summary(
            session, SimpleNamespace(get_messages=lambda: []),
        )
        assert summary == ""

    def test_get_messages_only_context_collects_artifacts(self):
        # Real ModelContext implementations expose get_messages() but no
        # ``messages`` attribute; pre-fix the getattr silently returned
        # None and the artifacts section never rendered for real contexts.
        context = SimpleNamespace(get_messages=lambda: [
            AssistantMessage(content="done"),
            ToolMessage(
                content="已写入文件 d:\\report\\分析结果.md",
                tool_call_id="t1",
            ),
        ])
        summary = _soft_stop_partial_result_summary(
            self._session(exists=False), context,
        )
        assert "工具产物：" in summary
        assert "d:\\report\\分析结果.md" in summary

    def test_get_messages_returning_none_tolerated(self):
        # A get_messages() returning None must degrade to no artifacts, not
        # raise.
        summary = _soft_stop_partial_result_summary(
            self._session(exists=False),
            SimpleNamespace(get_messages=lambda: None),
        )
        assert summary == ""


class TestSoftStopMaxContinues:
    """⑥: the recovery budget bridges RecoveryConfig.max_recovery_attempts
    through ctx.extra; missing/invalid values fall back to the default 1."""

    def _ctx(self, **extra):
        return SimpleNamespace(extra=extra)

    def test_missing_key_falls_back_to_default(self):
        assert _soft_stop_max_continues(self._ctx()) == 1

    def test_bridged_int_budget_honored(self):
        assert _soft_stop_max_continues(
            self._ctx(agent_ras_max_recovery_attempts=2),
        ) == 2

    def test_numeric_string_budget_coerced(self):
        assert _soft_stop_max_continues(
            self._ctx(agent_ras_max_recovery_attempts="3"),
        ) == 3

    def test_zero_budget_is_legal_immediate_exhaustion(self):
        # 0 means the soft-stop turn exhausts on the first hit.
        assert _soft_stop_max_continues(
            self._ctx(agent_ras_max_recovery_attempts=0),
        ) == 0

    def test_negative_budget_falls_back_to_default(self):
        assert _soft_stop_max_continues(
            self._ctx(agent_ras_max_recovery_attempts=-1),
        ) == 1

    def test_invalid_values_fall_back_to_default(self):
        for bad in ("abc", None, [2]):
            assert _soft_stop_max_continues(
                self._ctx(agent_ras_max_recovery_attempts=bad),
            ) == 1, f"value={bad!r} must fall back to 1"
