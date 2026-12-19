# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LlmThinkingLoopDetector tests — aligned with thinking_loop_lock_rail.py."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import Termination
from openjiuwen.core.foundation.llm import AssistantMessage
from openjiuwen.core.single_agent.agents.react_agent import (
    _truncate_soft_stop_tail,
)
from openjiuwen.harness.agent_ras.config import LlmThinkingLoopConfig
from openjiuwen.harness.agent_ras.detectors.llm_thinking_loop import (
    LlmThinkingLoopDetector,
    LoopDetector,
    _clause_canonical,
    _clause_similarity,
    _extract_lexical_key,
)
from openjiuwen.harness.agent_ras.models import AnomalyKind, Severity, Signal, SignalKind

# ---------------------------------------------------------------------------
# Synthetic L2 windows (anonymized; structure mirrors real FP shapes)
# ---------------------------------------------------------------------------

# Scenario 1: pixel checklist — multiple small similar pairs (union would FP;
# largest-cluster constraint should not).
WIN_PIXEL = """_map.json for P2 images. Let me check quickly.

Actually, let me just proceed. The template already has a background image, and for a content page with timeline and comparison, I don't need additional images. The task says image mapping is optional when missing.

Let me now write the complete HTML file.

I need to think about the exact pixel layout:

Content-safe: 1220 × 660px
- Header: 60px
- Main: flex-1 (660 - 60 - 30 - some gaps = ~560px)
- Footer: 30px
- Gaps: ~10px

Main area: ~560px height, 1220px width

Left column (flex-[3]): ~732px width
- Title: ~25px
- Timeline: ~525px (7 items × ~75px each)

Right column (flex-[2]): ~488px width
- Comparison card: ~280px
- Winters card: ~250px
- Gap: ~10px

Let me calculate more precisely:
- Main height: 660 - 60 (header) - 30 (footer) - 12 (gaps) = 558px
- Left column: 558px
  - Section title: 24px + 8px margin = 32px
  - Timeline: 558 - 32 = 526px
  - 7 items in 526px = ~75px per item

Each timeline item (75px):
- Year (16px bold) + Event name (14px) on one line: ~20px
- Description (12px): ~16px
- Padding/margin: ~39px (including dot, spacing)

This should work. Let me use a compact design.

For the right column:
- Comparison card: ~270px
  - Title: 24px + 8px = 32px
  - Table: 4 rows × ~50px = 200px
  - Padding: ~38px
- Winters card: ~278px
  - Title: 24px + 8px = 32px
  - 2 winter items: ~100px each = 200px
  - Padding: ~46px

This should fit.

OK, let me write the HTML now. I'll be very precise.

Actually, let me reconsider the timeline design. Instead of 7 individual items, let me group them into 3 phases with visual separation:

**Phase 1: foundation (stop overthinking and execute. Inputs ready:

1. Template shell (page-2.html) - read
2. Research content (research-P2.md) - read
3. Outline (outline.md) - read
4. Designer skill - loaded
5. Charts.md - read
6. Templ"""

# Scenario 2: multi-page research checklist / search-mode boilerplate.
WIN_CHECKLIST = """now i need to create 3 worker subagents in parallel, one for each content page (p2, p3, p4). each worker will:
read the research-writer skill.md
read the outline.md
generate research-p{n}.md for their assigned page
the output_dir is:
`/workspace/project/output/`
the research_depth for 3 content pages should be l1 (quick research, >=1200 words).
let me create all 3 worker subagents in the same message.let me break down the task:
read the skill instruction file at `/workspace/skills/research-writer/skill.md`
read the outline at the specified path
generate a deep research report fragment for p2 "early exploration (1943-1990s)"
write to `research-p2.md` in the output directory
research depth: l1 (>=1200 words)
search mode: auto
only research page 2, not other pages
let me start by reading the skill file and the outline.let me break down the task:
read the skill.md file first (must use skill_tool since it's a skill file)
read the outline.md file
generate a deep research report fragment for p3 (page 3) about "deep learning era (2006-2023)"
write to research-p3.md
research depth: l1 (>=1200 words)
search mode: auto
let me start by loading the skill and reading the outline.let me start by reading the skill.md file as required, and also read the outline t
**page scope**: p3 only
**research depth**: l1 (>=1200 words, >=3 sources per page)
**search mode**: auto
**output**: `research-p3.md` in the output directory
p3 details from outline:
- **title**: deep learning era — from alexnet to chatgpt (2006-2023)
- **type**: technology
- **research need**: yes
"""

# Scenario 3: digit-stripped same lexical key on research-p{n} file list.
WIN_SAME_KEY_DIGITS = """
- research-p2.md (约2650字)
- research-p3.md (约2100+字)
- research-p4.md (约2000+字)
- research-p5.md (约2200字)
- research-p6.md (约2300字)
- no need to read styles/{style_id}.md
for image preparation:
- {image_paths} is empty (no user-provided images)
"""

# Four disjoint similar pairs: union size=8, largest cluster size=2.
WIN_MULTI_SMALL_CLUSTERS = """
Comparison card height is about 280px for the layout.
Comparison card height is about 270px for the layout.
Winters card height is about 250px for the layout.
Winters card height is about 278px for the layout.
Title block uses 24px plus 8px margin totaling 32px.
Title block uses 24px and 8px margin totaling 32px.
Padding margin is about 38px around the card.
Padding margin is about 46px around the card.
"""


def _stream_chunk(text: str, chunk_type: str = "llm_output", member: str = "m") -> Signal:
    return Signal(
        kind=SignalKind.STREAM_CHUNK,
        member_name=member,
        chunk_type=chunk_type,
        chunk_text=text,
    )


class _CaptureAgents:
    def __init__(self, *, response: dict | str | None = None):
        self.calls: list[tuple[str, str, str, float]] = []
        # has_progress=False：完整死锁判决（判官确认无推进），不被
        # 缺字段兜底（semantic_deadlock_missing_progress_observe_only）降级。
        self._response = response or {
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": False,
            # 完整判决：契约要求 confidence 必填，缺失会降级 observe-only。
            "confidence": 0.9,
        }

    async def invoke_skill(self, *, role: str, skill_name: str, payload: str, timeout: float):
        self.calls.append((role, skill_name, payload, timeout))
        return self._response


class _SlowAgents:
    def __init__(self, *, delay: float, response: dict):
        self.delay = delay
        self.response = response

    async def invoke_skill(self, *, role: str, skill_name: str, payload: str, timeout: float):
        await asyncio.sleep(self.delay)
        return self.response


class TestSuffixCycle:
    @pytest.mark.asyncio
    async def test_ac001_suffix_cycle_low(self):
        det = LlmThinkingLoopDetector(
            LlmThinkingLoopConfig(
                detection_start_chars=1,
                window_max_chars=100,
                loop_repeat_threshold=5,
            )
        )
        pattern = "abcdefghij"
        text = pattern * 15  # >= window_max_chars (100)
        a = await det.observe(_stream_chunk(text))
        assert a is not None
        assert a.kind == AnomalyKind.LLM_THINKING_LOOP
        assert a.severity == Severity.LOW
        assert a.evidence.get("mode") == "suffix_cycle"
        assert a.evidence.get("channel") == "text_repetition"
        assert a.evidence.get("detection_layer") == "L1"
        assert a.evidence.get("hit_type") == "suffix_cycle"
        assert "start_pos" in a.evidence
        assert "threshold" in a.evidence

    def test_p_l1_loop_detector_suffix_cycle(self):
        detector = LoopDetector(min_text_length=10)
        result = detector.detect("abcdefghij" * 5, threshold=5)
        assert result.detected is True
        assert result.mode == "suffix_cycle"

    def test_p_l1_rangewozhu_repeated(self):
        """L1: Chinese phrase 「让我协助」 repeated N times (period via multi-copy >=10)."""
        # Single copy is 4 chars (< SUFFIX_CYCLE_MIN_PATTERN_LEN=10); 15 copies
        # yield a detectable period of 12 (=3 copies) with count>=5.
        text = "让我协助" * 15
        detector = LoopDetector(min_text_length=10)
        result = detector.detect(text, threshold=5)
        assert result.detected is True
        assert result.mode == "suffix_cycle"
        assert result.count >= 5

    @pytest.mark.asyncio
    async def test_p_l1_rangewozhu_via_observe(self):
        det = LlmThinkingLoopDetector(
            LlmThinkingLoopConfig(
                detection_start_chars=1,
                window_max_chars=100,
                loop_repeat_threshold=5,
            )
        )
        text = "让我协助" * 30  # >= window_max_chars
        a = await det.observe(_stream_chunk(text))
        assert a is not None
        assert a.evidence.get("mode") == "suffix_cycle"


class TestSimilarClauses:
    @pytest.mark.asyncio
    async def test_ac002_similar_clauses_medium(self):
        det = LlmThinkingLoopDetector(
            LlmThinkingLoopConfig(
                detection_start_chars=1,
                window_max_chars=100,
                loop_repeat_threshold=3,
                similar_clause_sim_threshold=0.9,
            )
        )
        target = "明白，我先看看当前磁盘状况，再开始测试"
        # Byte-identical clauses interleaved with distinct fillers: true
        # literal repeat on the observe path, non-contiguous so suffix_cycle
        # cannot fire first.
        core = (
            f"{target}。环境检查已经全部完成，等待后续操作安排。"
            f"{target}。网络连通性验证通过，可以继续推进任务。"
            f"{target}。"
        )
        # Prefix pad: L1/L2 FIFO keeps the tail within window_max_chars.
        text = ("前缀填充。" * 10) + core
        a = await det.observe(_stream_chunk(text))
        assert a is not None
        assert a.kind == AnomalyKind.LLM_THINKING_LOOP
        assert a.evidence.get("mode") == "similar_clauses"

    def test_p_l2_bare_step_digits_share_lexical_key(self):
        """Bare step digits stay out of lexical key so identical bodies collide."""
        k1 = _extract_lexical_key("第1步：检查配置是否正确")
        k2 = _extract_lexical_key("第2步：检查配置是否正确")
        assert k1 == k2
        assert "1" not in k1 and "2" not in k2

    def test_p_l2_cn_step_digit_variants_not_detected(self):
        """Incident 23a3d8a4: CN steps with identical bodies but incrementing
        digits are enum-variant edges — no longer trip L1/L2 (left to the L3
        semantic judge)."""
        text = "。".join(f"第{i}步：检查配置是否正确" for i in range(1, 6))
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is False

    def test_p_l2_different_step_bodies_not_detected(self):
        """Incrementing steps that do different work stay below similarity threshold."""
        bodies = [
            "检查磁盘剩余空间是否充足",
            "备份当前配置文件到临时目录",
            "重启相关服务并观察日志输出",
            "验证接口健康检查返回成功",
            "通知调用方可以继续发布版本",
        ]
        text = "。".join(f"第{i}步：{body}" for i, body in enumerate(bodies, start=1))
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is False

    def test_p_l2_identical_step_en_bodies_detected(self):
        """English Step N with identical bodies must hit after enum exempt removal."""
        # Newline-separated so normalize can strip each ``Step N:`` line prefix.
        text = "\n".join(
            f"Step {i}: process item and verify result" for i in range(1, 6)
        )
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is True
        assert result.mode == "similar_clauses"

    def test_l2_paraphrase_cycle_detected_by_fuzzy_tier(self):
        """L2 fuzzy tier: digit-free near-duplicate clauses covering the
        window are detected after the exact tier misses."""
        text = "。".join([
            "我需要再确认一下当前磁盘空间和网络连接是否正常",
            "我需要再确认一下当前磁盘空间和网络是否正常",
            "我需要再确认一下磁盘空间和网络连接是否正常",
            "我需要再确认一下当前的磁盘空间和网络连接是否正常",
            "我需要再确认一下磁盘空间与网络连接是否正常",
        ])
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is True
        assert result.mode == "similar_clauses"
        assert result.count == 5

    def test_l2_enum_only_variants_not_detected(self):
        """Numbering-only variants are enumerated items, not a loop; the fuzzy
        tier rejects such clusters and leaves them to the L3 judge."""
        text = "。".join(
            f"我需要再确认一下当前磁盘空间和网络连接是否正常并继续检查阶段{i}"
            for i in range(1, 6)
        )
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        assert detector.detect(text, threshold=5).detected is False

    def test_l2_fuzzy_cluster_low_coverage_not_detected(self):
        """Fuzzy cluster must cover a meaningful share of the window clauses."""
        text = "。".join([
            "我需要再确认一下当前磁盘空间和网络连接是否正常",
            "我需要再确认一下当前磁盘空间和网络是否正常",
            "我需要再确认一下磁盘空间和网络连接是否正常",
            "我需要再确认一下当前的磁盘空间和网络连接是否正常",
            "我需要再确认一下磁盘空间与网络连接是否正常",
        ] + [
            f"第{i}项检查内容与网络配置和磁盘空间完全无关的独立记录编号{i}"
            for i in range(1, 16)
        ])
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        assert detector.detect(text, threshold=5).detected is False

    def test_n_s3_research_p_list_not_detected(self):
        """Scenario 3: research-p2..p6 checklist must not false-positive after fix."""
        detector = LoopDetector(min_text_length=50, similar_clause_sim_threshold=0.95)
        result = detector.detect(WIN_SAME_KEY_DIGITS, threshold=5)
        assert result.detected is False

    def test_n_s3_lexical_key_keeps_glued_id_digits_drops_bare_counts(self):
        key_p2 = _extract_lexical_key("- research-p2.md (约2650字)")
        key_p3 = _extract_lexical_key("- research-p3.md (约2100+字)")
        assert "researchp2" in key_p2.split()
        assert "researchp3" in key_p3.split()
        assert "2650" not in key_p2
        assert "2100" not in key_p3
        assert key_p2 != key_p3

    def test_filename_underscore_digit_glues_into_token(self):
        """xxx_0 → xxx0 (separator deleted, not spaced); distinguishes xxx_1."""
        k0 = _extract_lexical_key("xxx_0.pdf")
        k1 = _extract_lexical_key("xxx_1.pdf")
        assert "xxx0" in k0.split()
        assert "xxx1" in k1.split()
        assert k0 != k1
        assert _clause_similarity("xxx_0.pdf", "xxx_1.pdf") < 0.95

    def test_filename_underscore_list_not_detected(self):
        text = "\n".join(f"- xxx_{i}.pdf (约{1000 + i * 50}字)" for i in range(5))
        detector = LoopDetector(min_text_length=20, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is False

    def test_n_s1_pixel_window_not_detected(self):
        """Pixel layout checklist: small pair clusters must not trip largest-CC L2."""
        detector = LoopDetector(min_text_length=100, similar_clause_sim_threshold=0.95)
        result = detector.detect(WIN_PIXEL, threshold=5)
        assert result.detected is False

    def test_n_s2_checklist_window_not_detected(self):
        """Multi-page research checklist boilerplate should not false-positive."""
        detector = LoopDetector(min_text_length=100, similar_clause_sim_threshold=0.95)
        result = detector.detect(WIN_CHECKLIST, threshold=5)
        assert result.detected is False

    def test_l2_largest_cluster_not_union_of_small_pairs(self):
        """Four size-2 clusters: union=8 would FP; largest CC=2 must not."""
        detector = LoopDetector(min_text_length=50, similar_clause_sim_threshold=0.95)
        result = detector.detect(WIN_MULTI_SMALL_CLUSTERS, threshold=5)
        assert result.detected is False

    def test_l2_largest_identical_group_still_detected(self):
        """Byte-identical clause group >= threshold still hits, interleaved
        with distinct fillers so suffix_cycle cannot fire first."""
        base = "我需要再确认一下当前磁盘空间和网络连接是否正常"
        text = "。".join([
            base,
            "先核对当前的系统服务列表",
            base,
            "磁盘占用数据已经记录完成",
            base,
            "接下来验证端口连通状态",
            base,
            "最后整理一次检查结论",
            base,
        ])
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is True
        assert result.mode == "similar_clauses"
        assert result.count == 5

    def test_p_l2_canonical_strips_head_enum_keeps_digits(self):
        """Canonical form: head enum prefixes strip; digits stay distinct."""
        assert _clause_canonical("Step 3: check config") == "check config"
        assert _clause_canonical("1. verify config") == "verify config"
        assert _clause_canonical("第1步：检查配置") != _clause_canonical(
            "第2步：检查配置"
        )

    def test_n_s4_enum_folder_checklist_not_detected(self):
        """Incident 23a3d8a4: enumerated folder checks whose only per-line
        difference is the folder number must not trip L1/L2."""
        text = "\n".join(
            f"Date: 2025.07.30 核对文件夹{i:03d}的内容与索引是否一致"
            for i in range(1, 6)
        )
        detector = LoopDetector(min_text_length=50, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is False

    def test_n_s5_word_count_drift_loop_not_detected(self):
        """Incident 15660738: word-count drift loop (bare digit varies per
        clause) must not trip L1/L2."""
        counts = [1200, 1350, 1500, 1650, 1800]
        text = "。".join(
            f"目前进度大约{c}字，还需要继续补充内容" for c in counts
        )
        detector = LoopDetector(min_text_length=10, similar_clause_sim_threshold=0.95)
        result = detector.detect(text, threshold=5)
        assert result.detected is False


class TestSkillTrigger:
    @pytest.mark.asyncio
    async def test_ac003_skill_triggered_incremental_excerpt(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
            loop_repeat_threshold=3,
        )
        agents = _CaptureAgents()
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append((anomaly, chunk_type))

        det = LlmThinkingLoopDetector(config, agents=agents)
        det.set_async_recovery_handler(handler)
        a = await det.observe(_stream_chunk("x" * 200))
        assert a is None
        assert det.has_eval_in_flight()
        for _ in range(100):
            if agents.calls:
                break
            await asyncio.sleep(0.01)
        assert len(agents.calls) >= 1
        assert len(agents.calls[0][2]) == 200
        for _ in range(100):
            if captured:
                break
            await asyncio.sleep(0.01)
        assert len(captured) == 1
        anomaly, chunk_type = captured[0]
        assert chunk_type == "llm_output"
        assert anomaly.kind == AnomalyKind.LLM_THINKING_DEAD_LOOP
        assert anomaly.evidence.get("mode") == "plan_execution_loop_lock"
        assert anomaly.evidence.get("channel") == "plan_execution"
        assert anomaly.evidence.get("thinking_excerpt") == "x" * 200
        assert anomaly.evidence.get("primary_fault") == "semantic_deadlock"

    @pytest.mark.asyncio
    async def test_ac003b_abnormal_json_response(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "text_degradation",
            "rationale": "garbled text",
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(config, agents=agents)
        det.set_async_recovery_handler(handler)
        a = await det.observe(_stream_chunk("x" * 200))
        assert a is None
        for _ in range(100):
            if captured:
                break
            await asyncio.sleep(0.01)
        assert len(captured) == 1
        anomaly = captured[0]
        assert anomaly.kind == AnomalyKind.LLM_THINKING_DEAD_LOOP
        assert anomaly.evidence.get("primary_fault") == "text_degradation"
        assert anomaly.evidence.get("skill_rationale") == "garbled text"

    @pytest.mark.asyncio
    async def test_ac004_skill_and_condition_not_met(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=10000,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
            loop_repeat_threshold=3,
        )
        agents = _CaptureAgents()
        det = LlmThinkingLoopDetector(config, agents=agents)
        await det.observe(_stream_chunk("x" * 3000))
        assert agents.calls == []
        await det.observe(_stream_chunk("x" * 1500))
        assert agents.calls == []


class TestFailOpen:
    @pytest.mark.asyncio
    async def test_ac005_skill_timeout_fail_open(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )

        class TimeoutAgents:
            async def invoke_skill(self, *, role, skill_name, payload, timeout):
                raise asyncio.TimeoutError("timed out")

        det = LlmThinkingLoopDetector(config, agents=TimeoutAgents())
        a = await det.observe(_stream_chunk("x" * 200))
        assert a is None

    @pytest.mark.asyncio
    async def test_ac06_skill_invalid_json_fail_open(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )

        class InvalidAgents:
            async def invoke_skill(self, *, role, skill_name, payload, timeout):
                return "maybe"

        det = LlmThinkingLoopDetector(config, agents=InvalidAgents())
        a = await det.observe(_stream_chunk("x" * 200))
        assert a is None

    @pytest.mark.asyncio
    async def test_ac06b_abnormal_false_fail_open(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        agents = _CaptureAgents(response={
            "abnormal": False,
            "primary_fault": "none",
        })
        det = LlmThinkingLoopDetector(config, agents=agents)
        a = await det.observe(_stream_chunk("x" * 200))
        assert a is None


class TestChannelIndependence:
    @pytest.mark.asyncio
    async def test_ac007_dual_channel_independent(self):
        det = LlmThinkingLoopDetector(
            LlmThinkingLoopConfig(detection_start_chars=1, window_max_chars=10000)
        )
        for _ in range(100):
            await det.observe(_stream_chunk("x" * 10, chunk_type="llm_output"))
        for _ in range(100):
            await det.observe(_stream_chunk("y" * 10, chunk_type="llm_reasoning"))
        assert det._buffers["llm_output"][0] == "x" * 1000
        assert det._buffers["llm_reasoning"][0] == "y" * 1000
        assert det._plan_exec_channel("llm_output").buffer == "x" * 1000
        assert det._plan_exec_channel("llm_reasoning").buffer == "y" * 1000

    @pytest.mark.asyncio
    async def test_unknown_channel_ignored(self):
        det = LlmThinkingLoopDetector(LlmThinkingLoopConfig())
        for _ in range(10):
            await det.observe(_stream_chunk("x", chunk_type="unknown_type"))
        assert "unknown_type" not in det._buffers


class TestTextRepetitionGating:
    @pytest.mark.asyncio
    async def test_l1_l2_waits_for_window_max_chars(self):
        det = LlmThinkingLoopDetector(
            LlmThinkingLoopConfig(detection_start_chars=1,
            window_max_chars=100, loop_repeat_threshold=5)
        )
        pattern = "abcdefghij"
        a = await det.observe(_stream_chunk(pattern * 5))
        assert a is None
        a = await det.observe(_stream_chunk(pattern * 5))
        assert a is not None
        assert a.evidence.get("mode") == "suffix_cycle"


class TestBeforeModelCallReset:
    @pytest.mark.asyncio
    async def test_before_model_call_clears_buffers(self):
        det = LlmThinkingLoopDetector(LlmThinkingLoopConfig())
        await det.observe(_stream_chunk("x" * 500))
        assert det._buffers["llm_output"][1] == 500
        await det.observe(Signal(kind=SignalKind.BEFORE_MODEL_CALL, member_name="m"))
        assert "llm_output" not in det._buffers


class TestPlanExecutionBuffer:
    @pytest.mark.asyncio
    async def test_await_in_flight_evals_waits_for_l3(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        det = LlmThinkingLoopDetector(config)
        ch = det._plan_exec_channel("llm_output")
        ch.eval_in_flight = True

        async def release():
            await asyncio.sleep(0.1)
            det.release_eval_in_flight()

        asyncio.create_task(release())
        await det.await_in_flight_evals(timeout=2.0)
        assert not det.has_eval_in_flight()

    @pytest.mark.asyncio
    async def test_l3_background_eval_non_blocking(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )

        class SlowAgents:
            async def invoke_skill(self, *, role, skill_name, payload, timeout):
                await asyncio.sleep(0.05)
                return {"abnormal": True, "primary_fault": "semantic_deadlock"}

        det = LlmThinkingLoopDetector(config, agents=SlowAgents())
        started = time.monotonic()
        a = await det.observe(_stream_chunk("x" * 200))
        elapsed = time.monotonic() - started
        assert a is None
        assert elapsed < 0.04
        assert det.has_eval_in_flight()
        await det.await_in_flight_evals(timeout=2.0)
        assert not det.has_eval_in_flight()

    @pytest.mark.asyncio
    async def test_l3_create_task_uses_empty_context(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )

        class InstantAgents:
            async def invoke_skill(self, *, role, skill_name, payload, timeout):
                return {"abnormal": False, "primary_fault": "none"}

        det = LlmThinkingLoopDetector(config, agents=InstantAgents())
        captured: dict = {}
        real_create_task = asyncio.create_task

        def spy_create_task(coro, *args, **kwargs):
            captured["kwargs"] = dict(kwargs)
            return real_create_task(coro, *args, **kwargs)

        with patch(
            "openjiuwen.harness.agent_ras.detectors.llm_thinking_loop.asyncio.create_task",
            side_effect=spy_create_task,
        ):
            await det.observe(_stream_chunk("x" * 200))
            await det.await_in_flight_evals(timeout=2.0)

        assert "context" in captured.get("kwargs", {})
        assert isinstance(captured["kwargs"]["context"], contextvars.Context)

    @pytest.mark.asyncio
    async def test_abnormal_keeps_eval_in_flight_until_release(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        gate = asyncio.Event()

        async def slow_handler(anomaly, chunk_type):
            await gate.wait()

        det = LlmThinkingLoopDetector(config, agents=_CaptureAgents())
        det.set_async_recovery_handler(slow_handler)
        await det.observe(_stream_chunk("x" * 200))
        for _ in range(100):
            if det._plan_exec_channel("llm_output").eval_in_flight:
                break
            await asyncio.sleep(0.01)
        assert det.has_eval_in_flight()
        gate.set()
        await asyncio.sleep(0.05)
        assert det.has_eval_in_flight()
        det.release_eval_in_flight()
        assert not det.has_eval_in_flight()

    @pytest.mark.asyncio
    async def test_abnormal_delays_release_until_handler_finishes(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        pending_applied = asyncio.Event()

        async def handler(anomaly, chunk_type):
            await asyncio.sleep(0.05)
            pending_applied.set()

        det = LlmThinkingLoopDetector(config, agents=_CaptureAgents())
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        for _ in range(100):
            if det._plan_exec_channel("llm_output").eval_in_flight:
                break
            await asyncio.sleep(0.01)
        assert det.has_eval_in_flight()
        assert not pending_applied.is_set()
        await pending_applied.wait()
        assert det.has_eval_in_flight()
        det.release_eval_in_flight()
        assert not det.has_eval_in_flight()

    @pytest.mark.asyncio
    async def test_abnormal_false_clears_eval_in_flight_immediately(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        det = LlmThinkingLoopDetector(
            config,
            agents=_CaptureAgents(response={"abnormal": False}),
        )
        await det.observe(_stream_chunk("x" * 200))
        for _ in range(100):
            if not det.has_eval_in_flight():
                break
            await asyncio.sleep(0.01)
        assert not det.has_eval_in_flight()

    @pytest.mark.asyncio
    async def test_reset_cancels_background_eval_and_blocks_stale_handler(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        handler_calls: list = []

        async def handler(anomaly, chunk_type):
            handler_calls.append(anomaly)

        det = LlmThinkingLoopDetector(
            config,
            agents=_SlowAgents(delay=0.2, response={"abnormal": True, "primary_fault": "text_degradation"}),
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert det.has_eval_in_flight()
        det.reset()
        assert not det.has_eval_in_flight()
        await asyncio.sleep(0.3)
        assert handler_calls == []

    @pytest.mark.asyncio
    async def test_await_in_flight_evals_times_out_and_releases(self):
        config = LlmThinkingLoopConfig(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        det = LlmThinkingLoopDetector(
            config,
            agents=_SlowAgents(delay=5.0, response={"abnormal": False}),
        )
        await det.observe(_stream_chunk("x" * 200))
        assert det.has_eval_in_flight()
        await det.await_in_flight_evals(0.1)
        assert not det.has_eval_in_flight()

    @pytest.mark.asyncio
    async def test_plan_execution_not_window_trimmed(self):
        config = LlmThinkingLoopConfig(
            window_max_chars=200,
            detection_start_chars=1,
            semantic_eval_chars=5000,
            semantic_content_enabled=True,
        )
        det = LlmThinkingLoopDetector(config)
        for _ in range(30):
            await det.observe(_stream_chunk("z" * 100))
        assert len(det._plan_exec_channel("llm_output").buffer) == 3000
        assert len(det._buffers["llm_output"][0]) <= config.window_max_chars


class TestWindowTruncation:
    @pytest.mark.asyncio
    async def test_ac009_window_truncation(self):
        config = LlmThinkingLoopConfig(
            window_max_chars=200,
            detection_start_chars=1,
            loop_repeat_threshold=3,
        )
        det = LlmThinkingLoopDetector(config)
        for _ in range(10):
            await det.observe(_stream_chunk("x" * 100))
        assert len(det._buffers["llm_output"][0]) <= config.window_max_chars


class _SeqAgents:
    """Skill agent returning a scripted sequence of verdicts (last repeats)."""

    def __init__(self, responses: list[dict]):
        self.responses = list(responses)
        self.calls: list[str] = []

    async def invoke_skill(self, *, role: str, skill_name: str, payload: str, timeout: float):
        self.calls.append(payload)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class TestOverthinkingProgressExemption:
    """BUG20261116410047: semantic_deadlock verdicts with progress evidence must
    be exempted from soft-stop (observe-only), bounded by caps; deadlock and
    no-progress verdicts keep raising anomalies as before."""

    def _config(self, **overrides):
        params = dict(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        params.update(overrides)
        return LlmThinkingLoopConfig(**params)

    async def _wait_until(self, predicate, attempts: int = 200):
        for _ in range(attempts):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return predicate()

    @pytest.mark.asyncio
    async def test_exempt_with_progress(self):
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": True,
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        await asyncio.sleep(0.05)
        ch = det._plan_exec_channel("llm_output")
        assert captured == []
        assert ch.progress_exempt_count == 1
        assert not ch.detection_latched
        assert ch.last_evaluated_pos == 200
        assert not det.has_eval_in_flight()

    @pytest.mark.asyncio
    async def test_exempt_tolerates_string_true(self):
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": "true",
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        await asyncio.sleep(0.05)
        assert captured == []
        assert det._plan_exec_channel("llm_output").progress_exempt_count == 1

    @pytest.mark.asyncio
    async def test_no_exempt_without_has_progress(self):
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": False,
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(lambda: captured)
        anomaly = captured[0]
        assert anomaly.evidence.get("primary_fault") == "semantic_deadlock"
        assert anomaly.evidence.get("skill_has_progress") is False
        assert det._plan_exec_channel("llm_output").detection_latched

    @pytest.mark.asyncio
    async def test_deadlock_with_progress_exempted(self):
        # P1 豁免扩展：判官标 semantic_deadlock 但自述 has_progress
        # → 判定自相矛盾，按误判豁免（仅观察，不软停）。
        # fixture 符合扩展后 SKILL.md 契约（semantic_deadlock 必填 has_progress，
        # 判官如实输出推进观察，即使与死锁判定矛盾）。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": True,
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        await asyncio.sleep(0.05)
        assert captured == []
        assert det._plan_exec_channel("llm_output").progress_exempt_count == 1

    @pytest.mark.asyncio
    async def test_deadlock_with_progress_exempt_disabled(self):
        # 关闭 semantic_deadlock 豁免开关后，死锁 + 有推进仍按原行为软停。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": True,
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(
            self._config(semantic_deadlock_progress_exempt=False), agents=agents,
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(lambda: captured)
        assert captured[0].evidence.get("primary_fault") == "semantic_deadlock"

    @pytest.mark.asyncio
    async def test_deadlock_low_confidence_observe_only(self, caplog):
        # P0-② 置信度门控：semantic_deadlock 置信度低于阈值 → 仅观察，不软停。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "confidence": 0.6,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        with caplog.at_level(logging.WARNING):
            await det.observe(_stream_chunk("x" * 200))
            assert await self._wait_until(
                lambda: agents.calls and not det.has_eval_in_flight()
            )
        await asyncio.sleep(0.05)
        assert captured == []
        assert not det._plan_exec_channel("llm_output").detection_latched
        assert any(
            "reason=low_confidence" in rec.getMessage()
            for rec in caplog.records
        )

    @pytest.mark.asyncio
    async def test_deadlock_high_confidence_still_latches(self):
        # 高置信度死锁（真死锁信号）不受门控影响，仍正常触发恢复。
        # fixture 显式 has_progress=False（完整判决：判官确认无推进）——
        # 显式无推进的死锁判决不被缺字段兜底降级。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": False,
            "confidence": 0.95,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(lambda: captured)
        assert captured[0].evidence.get("primary_fault") == "semantic_deadlock"
        assert captured[0].evidence.get("detection_layer") == "L3"
        assert captured[0].evidence.get("hit_type") == "plan_execution_loop_lock"
        assert "progress_novelty_baseline_windows" not in captured[0].evidence
        assert det._plan_exec_channel("llm_output").detection_latched

    @pytest.mark.asyncio
    async def test_deadlock_confidence_missing_observe_only(self, caplog):
        # 契约要求判官必须给出 confidence；缺失属于不完整判决 → 仅观察，
        # 日志 reason=confidence_missing（与 low_confidence 区分）。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": False,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        with caplog.at_level(logging.WARNING):
            await det.observe(_stream_chunk("x" * 200))
            assert await self._wait_until(
                lambda: agents.calls and not det.has_eval_in_flight()
            )
        await asyncio.sleep(0.05)
        assert captured == []
        assert not det._plan_exec_channel("llm_output").detection_latched
        assert any(
            "reason=confidence_missing" in rec.getMessage()
            for rec in caplog.records
        )

    @pytest.mark.asyncio
    async def test_deadlock_missing_has_progress_observe_only(self):
        # bf337187 契约缺口回归：高置信度（0.85-0.9，全 ≥0.8 绕过置信度门控）
        # 死锁判决缺失必填 has_progress 字段 → 判决不完整，降级 observe-only
        # 而非 fail-closed 必杀。健康会话不凭不完整判决被软停。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        await asyncio.sleep(0.05)
        assert captured == []
        assert not det._plan_exec_channel("llm_output").detection_latched
        # 缺字段降级不计入豁免计数（区别于 has_progress=true 的推进豁免）
        assert det._plan_exec_channel("llm_output").progress_exempt_count == 0

    @pytest.mark.asyncio
    async def test_deadlock_missing_has_progress_observe_only_disabled(self):
        # 关闭兜底开关后回退旧行为：缺 has_progress 的死锁判决仍必杀。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(
            self._config(
                semantic_deadlock_missing_progress_observe_only=False,
            ),
            agents=agents,
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(lambda: captured)
        assert captured[0].evidence.get("primary_fault") == "semantic_deadlock"
        assert det._plan_exec_channel("llm_output").detection_latched

    @pytest.mark.asyncio
    async def test_deadlock_low_confidence_and_missing_progress_still_observe_only(self):
        # 缺字段兜底与置信度门控叠加：低置信 + 缺 has_progress 双重降级信号，
        # 仍为 observe-only（置信度门控先命中，无异常抛出）。
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "confidence": 0.62,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        await asyncio.sleep(0.05)
        assert captured == []
        assert not det._plan_exec_channel("llm_output").detection_latched

    @pytest.mark.asyncio
    async def test_semantic_eval_circuit_breaker(self):
        # P2 熔断：判官连续失败达阈值后，本 channel 后续 L3 送审被禁用。
        class _FailingAgents:
            def __init__(self):
                self.calls = 0

            async def invoke_skill(self, *, role, skill_name, payload, timeout):
                self.calls += 1
                raise RuntimeError("judge gateway 405")

        agents = _FailingAgents()
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        ch = det._plan_exec_channel("llm_output")
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls >= 1 and not det.has_eval_in_flight()
        )
        assert not ch.eval_disabled
        await det.observe(_stream_chunk("y" * 200))
        assert await self._wait_until(
            lambda: agents.calls >= 2 and not det.has_eval_in_flight()
        )
        assert not ch.eval_disabled
        await det.observe(_stream_chunk("z" * 200))
        assert await self._wait_until(
            lambda: agents.calls >= 3 and not det.has_eval_in_flight()
        )
        assert ch.eval_disabled
        assert ch.consecutive_eval_failures == 3
        calls_after_break = agents.calls
        # 熔断后继续灌入增量：不再发起新的 L3 送审。
        await det.observe(_stream_chunk("w" * 400))
        await asyncio.sleep(0.1)
        assert agents.calls == calls_after_break
        assert captured == []

    @pytest.mark.asyncio
    async def test_exempt_cap_exhausted_then_anomaly(self):
        agents = _SeqAgents([
            {"abnormal": True, "primary_fault": "semantic_deadlock", "has_progress": True,
             "confidence": 0.9},
            {"abnormal": True, "primary_fault": "semantic_deadlock", "has_progress": True,
             "confidence": 0.9},
        ])
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(
            self._config(overthinking_progress_exempt_max=1), agents=agents,
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        assert det._plan_exec_channel("llm_output").progress_exempt_count == 1
        await det.observe(_stream_chunk("a" * 200))
        assert await self._wait_until(lambda: len(agents.calls) >= 2 and captured)
        anomaly = captured[0]
        assert anomaly.evidence.get("progress_exempt_count") == 1
        assert det._plan_exec_channel("llm_output").detection_latched

    @pytest.mark.asyncio
    async def test_exempt_applies_across_windows(self):
        # novelty 已删除：同一内容在后续窗口重复送判，只要判官自述有推进
        # 且未超豁免上限，仍按豁免处理（不再因「子句全见过」而收紧）。
        agents = _SeqAgents([
            {"abnormal": True, "primary_fault": "semantic_deadlock", "has_progress": True,
             "confidence": 0.9},
            {"abnormal": True, "primary_fault": "semantic_deadlock", "has_progress": True,
             "confidence": 0.9},
        ])
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        assert det._plan_exec_channel("llm_output").progress_exempt_count == 1
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: len(agents.calls) >= 2 and not det.has_eval_in_flight()
        )
        assert captured == []
        ch = det._plan_exec_channel("llm_output")
        assert ch.progress_exempt_count == 2
        assert not ch.detection_latched

    @pytest.mark.asyncio
    async def test_no_exempt_beyond_char_cap(self):
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": True,
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(
            self._config(overthinking_progress_exempt_max_chars=1), agents=agents,
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(lambda: captured)
        assert det._plan_exec_channel("llm_output").detection_latched

    @pytest.mark.asyncio
    async def test_exempt_disabled_by_config(self):
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": True,
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(
            self._config(overthinking_progress_exempt=False), agents=agents,
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(lambda: captured)
        assert det._plan_exec_channel("llm_output").detection_latched

    @pytest.mark.asyncio
    async def test_exempt_state_resets_per_model_call(self):
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "has_progress": True,
            "confidence": 0.9,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(
            self._config(overthinking_progress_exempt_max=1), agents=agents,
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        assert await self._wait_until(
            lambda: agents.calls and not det.has_eval_in_flight()
        )
        assert det._plan_exec_channel("llm_output").progress_exempt_count == 1
        det.reset()
        assert det._plan_exec_channel("llm_output").progress_exempt_count == 0
        assert captured == []


class TestUnsupportedFaultFailsOpen:
    """overthinking 已下线：模型仍输出该值时按 none 处理（解析失败 → fail-open）。"""

    @pytest.mark.asyncio
    async def test_legacy_overthinking_treated_as_none(self):
        agents = _CaptureAgents(response={
            "abnormal": True,
            "primary_fault": "overthinking",
            "has_progress": False,
            "confidence": 0.95,
        })
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(
            LlmThinkingLoopConfig(
                semantic_eval_chars=200,
                semantic_content_enabled=True,
                detection_start_chars=1,
                window_max_chars=100,
            ),
            agents=agents,
        )
        det.set_async_recovery_handler(handler)
        await det.observe(_stream_chunk("x" * 200))
        for _ in range(200):
            if agents.calls and not det.has_eval_in_flight():
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert captured == []
        ch = det._plan_exec_channel("llm_output")
        assert not ch.detection_latched
        assert ch.progress_exempt_count == 0


class TestL1CancelsInflightL3:
    """L1/L2 命中后取消在跑的 L3 评估，避免同一次异常重复处置。"""

    @pytest.mark.asyncio
    async def test_l1_hit_cancels_running_semantic_eval(self):
        class _SlowAgents:
            def __init__(self):
                self.started = asyncio.Event()
                self.cancelled = False
                self.calls = 0

            async def invoke_skill(
                self, *, role, skill_name, payload, timeout,
            ):
                self.calls += 1
                self.started.set()
                try:
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    self.cancelled = True
                    raise
                return {"abnormal": False, "primary_fault": "none"}

        agents = _SlowAgents()
        det = LlmThinkingLoopDetector(
            LlmThinkingLoopConfig(
                semantic_eval_chars=100,
                semantic_content_enabled=True,
                detection_start_chars=1,
                window_max_chars=100,
                loop_repeat_threshold=3,
            ),
            agents=agents,
        )
        ch = det._plan_exec_channel("llm_output")
        unique = "".join(chr(0x4E00 + i) for i in range(100))
        assert await det.observe(_stream_chunk(unique)) is None
        assert await asyncio.wait_for(agents.started.wait(), timeout=1)
        assert ch.eval_in_flight
        anomaly = await det.observe(_stream_chunk("测试句子。" * 40))
        assert anomaly is not None
        assert anomaly.evidence.get("detection_layer") in ("L1", "L2")
        assert ch.eval_in_flight is False
        assert ch.eval_task is None
        for _ in range(100):
            if agents.cancelled:
                break
            await asyncio.sleep(0.01)
        assert agents.cancelled is True


class TestL3Prescan:
    """L3 送审前对整段 excerpt 做无状态 L1/L2 预扫，补 4096/10K 节奏缺口。"""

    def _config(self, **overrides):
        params = dict(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        params.update(overrides)
        return LlmThinkingLoopConfig(**params)

    @pytest.mark.asyncio
    async def test_prescan_returns_l2_without_calling_skill(self):
        agents = _CaptureAgents(response={"abnormal": False, "primary_fault": "none"})
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)

        # 常规窗口只扫到前 120 字符；随后 80 字符尾巴（10 句重复）未达
        # window_max_chars 不被常规扫描覆盖，但累计增量已达送审门槛。
        assert await det.observe(_stream_chunk("甲" * 120)) is None
        anomaly = await det.observe(_stream_chunk("重复的测试句子。" * 10))
        await asyncio.sleep(0.05)

        assert anomaly is not None
        assert anomaly.evidence.get("detection_layer") in ("L1", "L2")
        assert anomaly.evidence.get("hit_type") in (
            "suffix_cycle", "similar_clauses",
        )
        assert anomaly.evidence.get("abs_start") == 120
        assert agents.calls == []
        assert captured == []
        ch = det._plan_exec_channel("llm_output")
        assert ch.detection_latched
        assert not ch.eval_in_flight
        assert not det.has_eval_in_flight()
        # 预扫只读：不推进送审游标，不消费常规扫描进度。
        assert ch.last_evaluated_pos == 0

    @pytest.mark.asyncio
    async def test_prescan_miss_still_starts_l3(self):
        agents = _CaptureAgents(response={"abnormal": False, "primary_fault": "none"})
        det = LlmThinkingLoopDetector(self._config(), agents=agents)

        unique = "".join(chr(0x4E00 + i) for i in range(200))
        assert await det.observe(_stream_chunk(unique)) is None
        for _ in range(100):
            if agents.calls and not det.has_eval_in_flight():
                break
            await asyncio.sleep(0.01)
        assert agents.calls, "unique excerpt must fall through to the L3 skill"


class TestWindowOverlap:
    """L1/L2 扫描步长可重叠，避免重复片段跨窗口边界漏检。"""

    def _config(self, **overrides):
        params = dict(
            semantic_content_enabled=False,
            detection_start_chars=1,
            window_max_chars=100,
            loop_repeat_threshold=5,
        )
        params.update(overrides)
        return LlmThinkingLoopConfig(**params)

    @staticmethod
    def _chunks():
        # 填充串以句号收尾，避免与重复句粘连成同一子句；长度 130 保证
        # 非重叠档先完成一次不含重复的扫描，使 last_scanned_pos 前进。
        filler1 = "".join(chr(0x4E00 + i) for i in range(129)) + "。"
        rep = "重复的测试句子。" * 5
        filler_a = "".join(chr(0x4E00 + 0x200 + i) for i in range(20))
        filler_b = "".join(chr(0x4E00 + 0x300 + i) for i in range(50))
        return filler1, rep, filler_a, filler_b

    @pytest.mark.asyncio
    async def test_overlap_catches_boundary_straddling_repeat(self):
        det = LlmThinkingLoopDetector(self._config(window_overlap_ratio=0.5))
        filler1, rep, filler_a, filler_b = self._chunks()

        # 重复片段位于 130~170：步长 100 时两次扫描各只看到 2~3 句（漏检）；
        # 步长 50 时 total=190 的窗口 90~190 能看到完整 5 句。
        assert await det.observe(_stream_chunk(filler1)) is None
        assert await det.observe(_stream_chunk(rep)) is None
        anomaly = await det.observe(_stream_chunk(filler_a))
        assert anomaly is not None
        assert anomaly.evidence["detection_layer"] in ("L1", "L2")
        assert await det.observe(_stream_chunk(filler_b)) is None

    @pytest.mark.asyncio
    async def test_no_overlap_misses_boundary_straddling_repeat(self):
        det = LlmThinkingLoopDetector(self._config(window_overlap_ratio=0.0))
        filler1, rep, filler_a, filler_b = self._chunks()

        assert await det.observe(_stream_chunk(filler1)) is None
        assert await det.observe(_stream_chunk(rep)) is None
        assert await det.observe(_stream_chunk(filler_a)) is None
        # 非重叠时下一次扫描的窗口已越过重复片段，凑不够阈值。
        assert await det.observe(_stream_chunk(filler_b)) is None


class TestPlanExecutionRepeatStart:
    """L3 首次死锁窗口起点（repeat_start_abs）的哨兵与释放语义。"""

    @staticmethod
    def _text(start: int, count: int) -> str:
        # 唯一字符序列：避免 L1/L2 字面重复抢先命中。
        return "".join(chr(0x4E00 + i) for i in range(start, start + count))

    @staticmethod
    def _config(**overrides):
        params = dict(
            semantic_eval_chars=200,
            semantic_content_enabled=True,
            detection_start_chars=1,
            window_max_chars=100,
        )
        params.update(overrides)
        return LlmThinkingLoopConfig(**params)

    @staticmethod
    async def _wait_until(predicate, attempts: int = 200):
        for _ in range(attempts):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    @staticmethod
    def _run(agents, captured: list):
        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(TestPlanExecutionRepeatStart._config(), agents=agents)
        det.set_async_recovery_handler(handler)
        return det

    @pytest.mark.asyncio
    async def test_zero_start_is_recorded_and_cleared_on_release(self):
        # 首窗从 0 起：0 是合法偏移，必须能与「未记录」区分，释放时清空。
        agents = _CaptureAgents()
        captured: list = []
        det = self._run(agents, captured)

        await det.observe(_stream_chunk(self._text(0, 200)))
        assert await self._wait_until(lambda: captured)
        assert det._plan_exec_channel("llm_output").repeat_start_abs == 0

        det.release_plan_execution_latch()
        assert det._plan_exec_channel("llm_output").repeat_start_abs is None

        # 推翻后的下一次真死锁记录它自己的窗口起点，而不是沿用旧值。
        captured.clear()
        await det.observe(_stream_chunk(self._text(200, 200)))
        assert await self._wait_until(lambda: captured)
        assert det._plan_exec_channel("llm_output").repeat_start_abs == 200

    @pytest.mark.asyncio
    async def test_release_clears_start_and_new_deadlock_uses_new_window(self):
        # 被推翻窗口的起点不能留给下一次真死锁，否则软停按旧起点裁剪。
        agents = _CaptureAgents()
        captured: list = []
        det = self._run(agents, captured)

        # 520 字符触发 buffer 裁剪，首窗起点为 120（>0）。
        await det.observe(_stream_chunk(self._text(0, 520)))
        assert await self._wait_until(lambda: captured)
        first = det._plan_exec_channel("llm_output").repeat_start_abs
        assert first == 120

        det.release_plan_execution_latch()
        assert det._plan_exec_channel("llm_output").repeat_start_abs is None

        captured.clear()
        await det.observe(_stream_chunk(self._text(520, 520)))
        assert await self._wait_until(lambda: captured)
        second = det._plan_exec_channel("llm_output").repeat_start_abs
        assert second == 640


class TestL1PatternConfig:
    """L1 周期长度边界可配，默认值与历史常量一致。"""

    @staticmethod
    def _pattern_text() -> str:
        pattern = "".join(chr(0x4E00 + i) for i in range(30))
        return pattern * 5

    def _config(self, **overrides):
        params = dict(
            semantic_content_enabled=False,
            detection_start_chars=1,
            window_max_chars=150,
            loop_repeat_threshold=5,
        )
        params.update(overrides)
        return LlmThinkingLoopConfig(**params)

    @pytest.mark.asyncio
    async def test_default_bounds_detect_long_period(self):
        det = LlmThinkingLoopDetector(self._config())
        anomaly = await det.observe(_stream_chunk(self._pattern_text()))
        assert anomaly is not None
        assert anomaly.evidence["hit_type"] == "suffix_cycle"

    @pytest.mark.asyncio
    async def test_narrowed_max_pattern_skips_long_period(self):
        det = LlmThinkingLoopDetector(self._config(l1_max_pattern_chars=20))
        assert await det.observe(_stream_chunk(self._pattern_text())) is None

    def test_invalid_pattern_bounds_rejected(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            self._config(l1_min_pattern_chars=200, l1_max_pattern_chars=100)


# 事故 09:28:45 首个 L3 判决的判官原始输出（confidence 0.95、has_progress=False）。
_INCIDENT_20261211_VERDICT = {
    "abnormal": True,
    "primary_fault": "semantic_deadlock",
    "has_progress": False,
    "confidence": 0.95,
    "rationale": (
        "反复在'grep file_list'与'read main function'、'直接写脚本'与"
        "'先验证格式'之间换说法纠结，多次回到同一分析路径，无新信息、"
        "无下一步结论，属原地打转"
    ),
}


class TestIncident20261211Replay:
    """BUG20261211437579 回归：回放事故现场 09:28:45 的真实 L3 excerpt。

    输入为事故日志中 L3 判官的送审原文（逐字 20000 字符，见 fixtures/
    incident_20261211_b15.json）；判决 JSON 取自同一次调用的判官输出
    （confidence 0.95、has_progress=False），因此该用例不依赖模型随机性。

    该 excerpt 在新的 L1/L2 配置下已能被字面相似命中；这里用高重复阈值
    隔离 L1/L2，锁定 L3 语义判决与 abs_start 软停裁剪这条修复链路。
    """

    FIXTURE = (
        Path(__file__).parent
        / "fixtures"
        / "incident_20261211_b15.json"
    )
    HEAD_CHARS = 12000

    @staticmethod
    def _config() -> LlmThinkingLoopConfig:
        return LlmThinkingLoopConfig(
            detection_start_chars=1,
            semantic_eval_chars=11000,
            semantic_content_enabled=True,
            window_max_chars=4096,
            # 隔离 L1/L2：该 excerpt 在默认阈值下会被字面检测先行命中。
            loop_repeat_threshold=10000,
        )

    @staticmethod
    async def _wait_until(predicate, attempts: int = 300) -> bool:
        for _ in range(attempts):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return predicate()

    @pytest.mark.asyncio
    async def test_real_excerpt_replays_semantic_deadlock_and_trims_tail(self):
        excerpt = json.loads(self.FIXTURE.read_text(encoding="utf-8"))["excerpt"]
        assert len(excerpt) == 20000

        head = "".join(chr(0x4E00 + i) for i in range(self.HEAD_CHARS))
        agents = _SeqAgents([
            {"abnormal": False, "primary_fault": "none"},
            dict(_INCIDENT_20261211_VERDICT),
        ])
        captured: list = []

        async def handler(anomaly, chunk_type):
            captured.append(anomaly)

        det = LlmThinkingLoopDetector(self._config(), agents=agents)
        det.set_async_recovery_handler(handler)

        assert await det.observe(
            _stream_chunk(head, chunk_type="llm_reasoning"),
        ) is None
        assert await self._wait_until(
            lambda: len(agents.calls) == 1 and not det.has_eval_in_flight()
        )

        assert await det.observe(
            _stream_chunk(excerpt, chunk_type="llm_reasoning"),
        ) is None
        assert await self._wait_until(lambda: captured)

        # 真实 excerpt 原样送审（增量恰为该 20000 字符窗口）。
        assert agents.calls[1] == excerpt

        evidence = captured[0].evidence
        assert evidence["detection_layer"] == "L3"
        assert evidence["mode"] == "plan_execution_loop_lock"
        assert evidence["primary_fault"] == "semantic_deadlock"
        assert evidence["skill_confidence"] == 0.95
        assert evidence["skill_has_progress"] is False
        assert evidence["thinking_excerpt"] == excerpt
        # 修复点：evidence 携带绝对起点，指向首次送审窗口的开始。
        assert evidence["abs_start"] == self.HEAD_CHARS
        assert evidence["excerpt_start_abs"] == self.HEAD_CHARS
        assert (
            det._plan_exec_channel("llm_reasoning").repeat_start_abs
            == self.HEAD_CHARS
        )

        # 软停裁剪：从 abs_start 截断，保留有产出的头部、丢弃循环尾巴。
        full_text = head + excerpt
        message = AssistantMessage(content="", reasoning_content=full_text)
        termination = Termination(
            StatusCode.CALLBACK_EXECUTION_ABORTED,
            msg="Agent RAS stream abort: thinking-loop",
            details={
                "chunk_type": "llm_reasoning",
                "abs_start": evidence["abs_start"],
            },
        )
        _truncate_soft_stop_tail(message, termination)
        assert message.reasoning_content == head
