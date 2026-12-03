# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LlmThinkingLoopDetector — aligned with ``thinking_loop_lock_rail.py`` (PR#3102).

Per stream type, maintain independent eval channels that never mix char/time
anchors across ``llm_output`` / ``llm_reasoning``:

  - **text_repetition** (L1/L2): runs on **both** ``llm_output`` and
    ``llm_reasoning`` via ``LoopDetector`` (suffix_cycle → similar_clauses),
    gated by ``detection_start_chars`` then ``window_max_chars`` since last scan
    (same value is the near-window FIFO size and min detect length).
  - **plan_execution** (L3): semantic Skill via ``RASAgents.invoke_skill``,
    runs on ``llm_reasoning`` and (temporarily) ``llm_output``, gated by
    ``detection_start_chars`` then incremental chars >= ``semantic_eval_chars``
    (default 10k).

``tool_calls.delta`` may still be emitted by ``ReActAgent`` (enterprise-dev
baseline), but this detector does not consume it — only visible assistant
``llm_output`` / ``llm_reasoning`` text is scanned.

``BEFORE_MODEL_CALL`` resets all channel state (per model_call isolation).
"""
from __future__ import annotations

import asyncio
import contextvars
import re
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.harness.agent_ras.agents.base import (
    FAULT_DOMAIN_LLM_THINKING_LOOP,
    NoOpAgentAdapter,
    SKILL_TIMEOUT_SECONDS,
    resolve_skill,
)
from openjiuwen.harness.agent_ras.agents.ras_agents import RASAgents
from openjiuwen.harness.agent_ras.detectors.base import AsyncRecoveryHandler
from openjiuwen.harness.agent_ras.config import LlmThinkingLoopConfig
from openjiuwen.harness.agent_ras.models import (
    Anomaly,
    AnomalyKind,
    Severity,
    Signal,
    SignalKind,
)


# Visible assistant token streams scanned for dead-loop text (L1/L2).
STREAM_CHANNELS: tuple[str, ...] = (
    "llm_output",
    "llm_reasoning",
)

# L3 semantic / plan_execution: temporarily includes llm_output for models
# that do not emit a separate reasoning stream (e.g. deepseek-chat).
L3_STREAM_CHANNELS: frozenset[str] = frozenset({"llm_reasoning", "llm_output"})

# --- LoopDetector constants (thinking_loop_lock_rail.py) ---
MIN_CLAUSE_LEN = 5
SUFFIX_CYCLE_MIN_PATTERN_LEN = 10
SUFFIX_CYCLE_MAX_PATTERN_LEN = 150
SUFFIX_CYCLE_TAIL_WINDOW = 600

_CODE_FENCE_RE = re.compile(r"```[\w]*\n.*?```", re.DOTALL)
_CLAUSE_SPLIT_RE = re.compile(r"[。！？\n]+")
# Delete separators (underscore, punctuation, whitespace) — do NOT replace with
# spaces — so xxx_0 → xxx0 and stays one identifier token after findall.
_NON_LEXICAL_CHAR_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fff]+")
# Keep digits glued to letters (p2, v1, xxx0); bare counts (2650字) stay out.
_LEXICAL_TOKEN_RE = re.compile(
    r"[a-zA-Z]+[0-9]*|[0-9]+[a-zA-Z]+|[\u4e00-\u9fff]+"
)
_NORMALIZE_PREFIX_RE = re.compile(r"(^|\n)\s*(\d+[.)]\s*|step\s+[\dA-Z]+:\s*)")


@dataclass
class DetectionResult:
    detected: bool = False
    start_pos: int = 0
    mode: str = ""
    count: int = 0
    threshold: int = 0


def is_degenerate(text: str) -> bool:
    if not text:
        return True
    stripped = text.strip()
    if not stripped:
        return True
    unique_chars = set(stripped.replace(" ", "").replace("\n", "").replace("\t", ""))
    if len(unique_chars) <= 2:
        return True
    total = len(text)
    whitespace = sum(1 for c in text if c.isspace())
    if total > 0 and whitespace / total >= 0.7:
        return True
    return False


def _strip_code_fences(text: str) -> str:
    return _CODE_FENCE_RE.sub("", text)


def _extract_lexical_key(clause: str) -> str:
    if not clause:
        return ""
    lowered = clause.lower()
    compact = _NON_LEXICAL_CHAR_RE.sub("", lowered)
    tokens = _LEXICAL_TOKEN_RE.findall(compact)
    return " ".join(tokens)


def _clause_lexical_char_len(clause: str) -> int:
    return len(_extract_lexical_key(clause).replace(" ", ""))


def _split_clauses(text: str) -> list[str]:
    cleaned = _strip_code_fences(text)
    parts = _CLAUSE_SPLIT_RE.split(cleaned)
    clauses: list[str] = []
    for part in parts:
        stripped = part.strip()
        if len(stripped) <= MIN_CLAUSE_LEN:
            continue
        if _clause_lexical_char_len(stripped) <= MIN_CLAUSE_LEN:
            continue
        clauses.append(stripped)
    return clauses


def _clause_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    key_a = _extract_lexical_key(a)
    key_b = _extract_lexical_key(b)
    if not key_a or not key_b:
        return 0.0
    if (
        len(key_a.replace(" ", "")) <= MIN_CLAUSE_LEN
        or len(key_b.replace(" ", "")) <= MIN_CLAUSE_LEN
    ):
        return 0.0
    return SequenceMatcher(None, key_a, key_b).ratio()


def _clause_positions_in_text(text: str, clauses: list[str]) -> list[int]:
    positions: list[int] = []
    search_from = 0
    for clause in clauses:
        idx = text.find(clause, search_from)
        if idx < 0:
            idx = search_from
        positions.append(idx)
        search_from = idx + max(1, len(clause))
    return positions


def normalize(text: str) -> str:
    if not text:
        return text
    try:
        text = text.lower()
        text = re.sub(r"[^\S\n]+", " ", text)
        text = _NORMALIZE_PREFIX_RE.sub(r"\1", text)
        return text
    except Exception:
        return text


def _strategy_suffix_cycle(
    text: str,
    threshold: int,
    tail: int = SUFFIX_CYCLE_TAIL_WINDOW,
    min_p: int = SUFFIX_CYCLE_MIN_PATTERN_LEN,
    max_p: int = SUFFIX_CYCLE_MAX_PATTERN_LEN,
) -> Optional[DetectionResult]:
    if len(text) < threshold * min_p:
        return None
    tail_text = text[-tail:]
    max_period = min(max_p, len(tail_text) // threshold)
    if max_period < min_p:
        return None
    for p_len in range(min_p, max_period + 1):
        pat = tail_text[-p_len:]
        if is_degenerate(pat):
            continue
        repeats = 0
        i = len(tail_text) - p_len
        while i >= 0:
            if tail_text[i:i + p_len] == pat:
                repeats += 1
                if repeats >= threshold:
                    break
                i -= p_len
            else:
                break
        if repeats >= threshold:
            offset_in_tail = len(tail_text) - repeats * p_len
            start_pos = max(0, len(text) - len(tail_text) + offset_in_tail)
            return DetectionResult(
                detected=True,
                start_pos=start_pos,
                mode="suffix_cycle",
                count=repeats,
                threshold=threshold,
            )
    return None


def _clause_canonical(clause: str) -> str:
    """Canonical clause form for the byte-identity repetition edge.

    Reuses window-level normalize semantics at clause granularity — case
    folding, whitespace collapsing, clause-head enumerating prefixes
    (``1.`` / ``2)`` / ``Step 3:``) are stripped — while digits stay
    PRESERVED, unlike the digit-collapsing lexical key. Enumerated
    variants (``第1步：检查配置`` vs ``第2步：检查配置``) therefore remain
    distinct and no longer fold into one repetition group.
    """
    if not clause:
        return ""
    return normalize(clause).strip()


def _strategy_similar_clauses(
    text: str,
    threshold: int,
    sim_threshold: float,
) -> Optional[DetectionResult]:
    clauses = _split_clauses(text)
    if len(clauses) < threshold:
        return None

    # Two-tier edges (incident 23a3d8a4): only byte-identical canonical
    # clauses count toward the threshold — group clauses by canonical form
    # and take the largest exact-identity group. Pairs differing only in
    # digits / enumerating prefixes (enum-variant edges) and lexically
    # similar paraphrases no longer trip L1/L2; those gray shapes are left
    # to the L3 semantic judge (has_progress / novelty). ``sim_threshold``
    # stays in the signature for config/deployment compatibility only.
    groups: dict[str, list[int]] = {}
    for idx, clause in enumerate(clauses):
        canonical = _clause_canonical(clause)
        if not canonical:
            continue
        groups.setdefault(canonical, []).append(idx)
    if not groups:
        return None

    best_group = max(groups.values(), key=len)
    if len(best_group) < threshold:
        return None

    positions = _clause_positions_in_text(text, clauses)
    start_pos = min(positions[i] for i in best_group)
    return DetectionResult(
        detected=True,
        start_pos=start_pos,
        mode="similar_clauses",
        count=len(best_group),
        threshold=threshold,
    )


def _truncate_snippet(text: str, max_chars: int = 500) -> str:
    """Return up to max_chars of ``text``, appending ``…<truncated>`` if longer.

    Used to keep log messages readable while still including actionable
    excerpts of the offending loop text.
    """
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…<truncated>"


@dataclass
class LoopDetector:
    """Literal loop detector — suffix_cycle → similar_clauses (stateless)."""

    min_text_length: int = 80
    # Kept for config/deployment compatibility: similar_clauses now counts
    # byte-identical canonical clauses only — this threshold no longer
    # participates in tripping decisions.
    similar_clause_sim_threshold: float = 0.95
    _strategies: list = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        sim_th = self.similar_clause_sim_threshold
        self._strategies = [
            ("suffix_cycle", _strategy_suffix_cycle),
            (
                "similar_clauses",
                lambda text, threshold: _strategy_similar_clauses(
                    text, threshold, sim_threshold=sim_th,
                ),
            ),
        ]

    def detect(self, text: str, threshold: int = 5) -> DetectionResult:
        if not text or len(text) < self.min_text_length:
            return DetectionResult(detected=False, threshold=threshold)
        if is_degenerate(text):
            return DetectionResult(detected=False, threshold=threshold)
        norm = normalize(text)
        for _mode_name, strategy in self._strategies:
            try:
                result = strategy(norm, threshold)
            except Exception:
                logger.debug(
                    "[LoopDetector] strategy %s failed",
                    _mode_name,
                    exc_info=True,
                )
                result = None
            if result is not None:
                return result
        return DetectionResult(detected=False, threshold=threshold)


@dataclass
class _TextRepetitionChannel:
    buffer: str = ""
    total_length: int = 0
    last_scanned_pos: int = 0
    detection_latched: bool = False


def _excerpt_clause_keys(text: str) -> set[str]:
    """评估窗口的非空子句键集合（用于推进新颖度的程序化证据）。"""
    keys: set[str] = set()
    for clause in _split_clauses(text):
        key = _extract_lexical_key(clause)
        if key:
            keys.add(key)
    return keys


@dataclass
class _PlanExecutionChannel:
    buffer: str = ""
    total_length: int = 0
    last_evaluated_pos: int = 0
    last_evaluated_at: float = field(default_factory=time.monotonic)
    model_call_start: float = field(default_factory=time.monotonic)
    eval_in_flight: bool = False
    detection_latched: bool = False
    # overthinking 推进豁免状态（随 channel 生命周期，即每模型调用重置）
    seen_clause_keys: frozenset[str] = frozenset()
    # 已并入 seen_clause_keys 的评估窗口数（novelty 基线计数）：首个评估窗口
    # 基线为空时 novelty 恒为 1.0，不代表推进——复核 payload 据此甄别其信息量。
    seen_window_count: int = 0
    progress_exempt_count: int = 0
    # L3 判官连续失败熔断（P2 观测性）：判官不可达时快速失败会以增量节奏
    # 反复重试（曾观测到一次任务内 13 次在途调用），烧钱且无告警。连续失败
    # 达阈值后熔断本 channel 的后续 L3 送审，仅保留 L1/L2 本地检测。
    consecutive_eval_failures: int = 0
    eval_disabled: bool = False


@dataclass
class _SemanticEvalJob:
    ch: _PlanExecutionChannel
    excerpt: str
    trigger_buffer_len: int
    chunk_type: str
    member: str
    generation: int


class LlmThinkingLoopDetector:
    """Dual-channel LLM thinking-loop detector aligned with ThinkingLoopLockRail."""

    def __init__(
        self,
        config: LlmThinkingLoopConfig | None = None,
        agents: RASAgents | None = None,
    ) -> None:
        self._config = config or LlmThinkingLoopConfig()
        self._agents = agents or RASAgents(NoOpAgentAdapter())
        self._text_rep: dict[str, _TextRepetitionChannel] = {}
        self._plan_exec: dict[str, _PlanExecutionChannel] = {}
        self._buffers: dict[str, tuple[str, int]] = {}
        self._async_recovery_handler: AsyncRecoveryHandler | None = None
        self._generation = 0
        self._eval_tasks: set[asyncio.Task] = set()

    @property
    def name(self) -> str:
        return "llm_thinking_loop"

    def set_async_recovery_handler(
        self,
        handler: AsyncRecoveryHandler | None,
    ) -> None:
        self._async_recovery_handler = handler

    def has_async_recovery_in_flight(self) -> bool:
        return self.has_eval_in_flight()

    async def await_async_recovery(self, timeout: float) -> None:
        await self.await_in_flight_evals(timeout)

    def release_async_recovery(self) -> None:
        self.release_eval_in_flight()

    def reset(self) -> None:
        # Log per-model-call stream char totals before clearing.
        if self._generation > 0 and (self._text_rep or self._plan_exec):
            tr_parts: list[str] = []
            for ct, ch in self._text_rep.items():
                tr_parts.append(
                    f"{ct}(total={ch.total_length} scanned={ch.last_scanned_pos}"
                    f" latched={ch.detection_latched})"
                )
            pe_parts: list[str] = []
            for ct, ch in self._plan_exec.items():
                pe_parts.append(
                    f"{ct}(total={ch.total_length} last_eval={ch.last_evaluated_pos}"
                    f" latched={ch.detection_latched} in_flight={ch.eval_in_flight}"
                    f" exempt={ch.progress_exempt_count})"
                )
            logger.info(
                "[LlmThinkingLoopDetector] model_call end generation=%d "
                "detection_start_chars=%d "
                "text_rep=[%s] plan_exec=[%s]",
                self._generation,
                self._config.detection_start_chars,
                " ".join(tr_parts) if tr_parts else "none",
                " ".join(pe_parts) if pe_parts else "none",
            )

        self._generation += 1
        self._cancel_eval_tasks()
        self._text_rep.clear()
        self._plan_exec.clear()
        self._buffers.clear()

    def release_text_repetition_latch(self) -> None:
        """Allow L1/L2 re-detection after recovery normal in the same model call.

        Clears ``detection_latched`` and advances ``last_scanned_pos`` so the next
        scan requires ``window_max_chars`` of new text (avoids instant re-fire
        on the already-confirmed loop buffer).
        """
        for ch in self._text_rep.values():
            ch.detection_latched = False
            ch.last_scanned_pos = len(ch.buffer)

    def release_plan_execution_latch(self) -> None:
        """Allow L3 semantic re-detection after Reviewer normal / fail-open.

        Clears ``detection_latched`` / ``eval_in_flight`` and advances the eval
        cursor so the next skill invoke needs a fresh ``semantic_eval_chars``
        window of new text.
        """
        now = time.monotonic()
        for ch in self._plan_exec.values():
            ch.detection_latched = False
            ch.eval_in_flight = False
            ch.last_evaluated_pos = len(ch.buffer)
            ch.last_evaluated_at = now

    def release_after_recovery_normal(self) -> None:
        """Release L1/L2 and L3 latches after automatic recovery normal / fail-open."""
        self.release_text_repetition_latch()
        self.release_plan_execution_latch()

    # Backward-compatible alias used by older tests / callers.
    release_after_hitl_yes = release_after_recovery_normal

    def _cancel_eval_tasks(self) -> None:
        for task in list(self._eval_tasks):
            task.cancel()
        self._eval_tasks.clear()

    async def aclose(self) -> None:
        """Cancel and join semantic evaluation tasks."""
        tasks = list(self._eval_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._eval_tasks.clear()

    def has_eval_in_flight(self) -> bool:
        if self._eval_tasks:
            return True
        return any(ch.eval_in_flight for ch in self._plan_exec.values())

    def release_eval_in_flight(self) -> None:
        self._cancel_eval_tasks()
        for ch in self._plan_exec.values():
            ch.eval_in_flight = False

    async def await_in_flight_evals(self, timeout: float) -> None:
        """Wait for in-progress L3 skill invocations (used by AgentRASRail.after_invoke)."""
        if timeout <= 0:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.has_eval_in_flight():
                return
            pending = [t for t in self._eval_tasks if not t.done()]
            if pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                done, _ = await asyncio.wait(
                    pending,
                    timeout=min(0.05, remaining),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.warning(
                            "[LlmThinkingLoopDetector] eval task failed "
                            "during await_in_flight_evals",
                            exc_info=True,
                        )
            else:
                await asyncio.sleep(0.05)

        if self.has_eval_in_flight():
            logger.warning(
                "[LlmThinkingLoopDetector] await_in_flight_evals timed out after %.1fs",
                timeout,
            )
            self.release_eval_in_flight()

    def _text_rep_channel(self, chunk_type: str) -> _TextRepetitionChannel:
        ch = self._text_rep.get(chunk_type)
        if ch is None:
            ch = _TextRepetitionChannel()
            self._text_rep[chunk_type] = ch
        return ch

    def _plan_exec_channel(self, chunk_type: str) -> _PlanExecutionChannel:
        ch = self._plan_exec.get(chunk_type)
        if ch is None:
            now = time.monotonic()
            ch = _PlanExecutionChannel(
                model_call_start=now,
                last_evaluated_at=now,
            )
            self._plan_exec[chunk_type] = ch
        return ch

    @staticmethod
    def _trim_text_rep_buffer(
        buffer: str,
        max_chars: int,
        pos_markers: list[int],
    ) -> tuple[str, list[int]]:
        if max_chars <= 0 or len(buffer) <= max_chars:
            return buffer, pos_markers
        overflow = len(buffer) - max_chars
        buffer = buffer[overflow:]
        pos_markers = [max(0, p - overflow) for p in pos_markers]
        return buffer, pos_markers

    @staticmethod
    def _parse_skill_abnormal(result: Any) -> bool:
        if not isinstance(result, dict):
            return False
        return result.get("abnormal") is True

    async def observe(self, signal: Signal) -> Optional[Anomaly]:
        try:
            if signal.kind == SignalKind.STREAM_CHUNK:
                return await self._observe_stream(signal)
            if signal.kind == SignalKind.BEFORE_MODEL_CALL:
                self.reset()
                return None
            return None
        except Exception:
            logger.warning(
                "[LlmThinkingLoopDetector] observe failed member=%s kind=%s",
                signal.member_name,
                signal.kind,
                exc_info=True,
            )
            return None

    async def _observe_stream(self, signal: Signal) -> Optional[Anomaly]:
        chunk_type = signal.chunk_type
        if chunk_type not in STREAM_CHANNELS:
            return None
        text = signal.chunk_text or ""
        if not text:
            return None

        tr = self._text_rep_channel(chunk_type)
        run_l3 = chunk_type in L3_STREAM_CHANNELS
        pe = self._plan_exec_channel(chunk_type) if run_l3 else None

        if tr.detection_latched and (pe is None or pe.detection_latched):
            return None

        tr.buffer += text
        tr.total_length += len(text)
        tr.buffer, [tr.last_scanned_pos] = self._trim_text_rep_buffer(
            tr.buffer,
            self._config.window_max_chars,
            [tr.last_scanned_pos],
        )
        self._buffers[chunk_type] = (tr.buffer, tr.total_length)

        if pe is not None:
            pe.buffer += text
            pe.total_length += len(text)
            semantic_window = max(
                self._config.window_max_chars,
                self._config.semantic_eval_chars * 2,
            )
            if len(pe.buffer) > semantic_window:
                overflow = len(pe.buffer) - semantic_window
                pe.buffer = pe.buffer[overflow:]
                pe.last_evaluated_pos = max(0, pe.last_evaluated_pos - overflow)

        start_chars = self._config.detection_start_chars

        if (
            not tr.detection_latched
            and tr.total_length >= start_chars
        ):
            anomaly = self._run_text_repetition(
                tr, chunk_type, signal.member_name, text,
            )
            if anomaly is not None:
                return anomaly

        if (
            pe is not None
            and not pe.detection_latched
            and pe.total_length >= start_chars
        ):
            return await self._maybe_invoke_semantic_skill(
                pe, chunk_type, signal.member_name,
            )
        return None

    def _run_text_repetition(
        self,
        ch: _TextRepetitionChannel,
        chunk_type: str,
        member: str,
        last_chunk_text: str,
    ) -> Optional[Anomaly]:
        pending = len(ch.buffer) - ch.last_scanned_pos
        if pending < self._config.window_max_chars:
            return None

        ch.last_scanned_pos = len(ch.buffer)
        detector = LoopDetector(
            min_text_length=self._config.window_max_chars,
            similar_clause_sim_threshold=self._config.similar_clause_sim_threshold,
        )
        result = detector.detect(ch.buffer, threshold=self._config.loop_repeat_threshold)
        if not result.detected:
            return None

        logger.warning(
            "[LlmThinkingLoopDetector] L1/L2 text repetition DETECTED "
            "member=%s chunk_type=%s mode=%s "
            "total_chars=%d buffer_chars=%d repeat_count=%d threshold=%d "
            "content_snippet=%s",
            member,
            chunk_type,
            result.mode,
            ch.total_length,
            len(ch.buffer),
            result.count,
            result.threshold,
            _truncate_snippet(ch.buffer),
        )

        ch.detection_latched = True
        severity = Severity.LOW if result.mode == "suffix_cycle" else Severity.MEDIUM
        chunk_start = len(ch.buffer) - len(last_chunk_text)
        keep_len = (
            max(0, result.start_pos - chunk_start)
            if result.start_pos > chunk_start
            else 0
        )
        return self._build_anomaly(
            AnomalyKind.LLM_THINKING_LOOP,
            severity,
            member,
            {
                "mode": result.mode,
                "channel": "text_repetition",
                "recovery_profile": "thinking_loop_text_rep",
                "count": result.count,
                "start_pos": result.start_pos,
                "threshold": result.threshold,
                "buffer_len": ch.total_length,
                "chunk_type": chunk_type,
                "scanned_text": ch.buffer,
                "stream_chunk_keep_len": keep_len,
            },
        )

    async def _maybe_invoke_semantic_skill(
        self,
        ch: _PlanExecutionChannel,
        chunk_type: str,
        member: str,
    ) -> Optional[Anomaly]:
        if not self._config.semantic_content_enabled or ch.eval_in_flight or ch.eval_disabled:
            return None

        incremental_len = len(ch.buffer) - ch.last_evaluated_pos
        if incremental_len < self._config.semantic_eval_chars:
            return None

        excerpt = ch.buffer[ch.last_evaluated_pos:]
        if not excerpt.strip():
            ch.last_evaluated_pos = len(ch.buffer)
            ch.last_evaluated_at = time.monotonic()
            return None

        ch.eval_in_flight = True
        trigger_buffer_len = len(ch.buffer)
        excerpt_copy = excerpt
        generation = self._generation
        logger.info(
            "[LlmThinkingLoopDetector] L3 semantic eval TASK_START "
            "member=%s chunk_type=%s "
            "total_chars=%d incremental_chars=%d semantic_eval_chars=%d "
            "excerpt_preview=%s",
            member,
            chunk_type,
            ch.total_length,
            incremental_len,
            self._config.semantic_eval_chars,
            _truncate_snippet(excerpt),
        )
        # Empty Context cuts parent write_stream ContextVars (_current_session,
        # tool_batch, cwd) so nested detection does not inherit host state.
        task = asyncio.create_task(
            self._run_semantic_eval(
                _SemanticEvalJob(
                    ch=ch,
                    excerpt=excerpt_copy,
                    trigger_buffer_len=trigger_buffer_len,
                    chunk_type=chunk_type,
                    member=member,
                    generation=generation,
                )
            ),
            context=contextvars.Context(),
        )
        self._eval_tasks.add(task)
        task.add_done_callback(self._eval_tasks.discard)
        return None

    async def _run_semantic_eval(self, job: _SemanticEvalJob) -> None:
        t0 = time.monotonic()
        ch = job.ch
        excerpt = job.excerpt
        trigger_buffer_len = job.trigger_buffer_len
        chunk_type = job.chunk_type
        member = job.member
        generation = job.generation
        if generation != self._generation:
            logger.info(
                "[LlmThinkingLoopDetector] semantic eval aborted "
                "member=%s reason=stale_generation elapsed_ms=%d",
                member,
                int((time.monotonic() - t0) * 1000),
            )
            return
        abnormal = False
        skill_result: dict[str, Any] = {}
        detection_skill = resolve_skill(FAULT_DOMAIN_LLM_THINKING_LOOP, "detection")
        t1 = time.monotonic()
        try:
            result = await self._agents.invoke_skill(
                role="detection",
                skill_name=detection_skill,
                payload=excerpt,
                timeout=float(SKILL_TIMEOUT_SECONDS),
            )
            invoke_ms = int((time.monotonic() - t1) * 1000)
            ch.consecutive_eval_failures = 0
            if isinstance(result, dict):
                skill_result = result
            abnormal = self._parse_skill_abnormal(skill_result)
            total_ms = int((time.monotonic() - t0) * 1000)
            if not abnormal:
                fail_reason = (
                    skill_result.get("fail_open_reason")
                    if isinstance(skill_result, dict)
                    else None
                )
                if not skill_result:
                    logger.warning(
                        "[LlmThinkingLoopDetector] semantic eval fail-open "
                        "member=%s skill=%s reason=empty_result "
                        "total_ms=%d invoke_ms=%d excerpt_chars=%d",
                        member,
                        detection_skill,
                        total_ms,
                        invoke_ms,
                        len(excerpt),
                    )
                elif fail_reason:
                    logger.warning(
                        "[LlmThinkingLoopDetector] semantic eval fail-open "
                        "member=%s skill=%s reason=%s "
                        "total_ms=%d invoke_ms=%d excerpt_chars=%d",
                        member,
                        detection_skill,
                        fail_reason,
                        total_ms,
                        invoke_ms,
                        len(excerpt),
                    )
                else:
                    logger.info(
                        "[LlmThinkingLoopDetector] semantic eval normal "
                        "member=%s skill=%s "
                        "total_ms=%d invoke_ms=%d excerpt_chars=%d",
                        member,
                        detection_skill,
                        total_ms,
                        invoke_ms,
                        len(excerpt),
                    )
        except Exception as exc:
            total_ms = int((time.monotonic() - t0) * 1000)
            ch.consecutive_eval_failures += 1
            max_failures = self._config.semantic_eval_max_consecutive_failures
            if 0 < max_failures <= ch.consecutive_eval_failures:
                ch.eval_disabled = True
                logger.error(
                    "[LlmThinkingLoopDetector] L3 semantic eval CIRCUIT BREAKER OPEN "
                    "member=%s consecutive_failures=%d/%d "
                    "chunk_type=%s total_chars=%d — further L3 evals disabled for "
                    "this channel (L1/L2 local detection remains active)",
                    member,
                    ch.consecutive_eval_failures,
                    max_failures,
                    chunk_type,
                    ch.total_length,
                )
            logger.warning(
                "[LlmThinkingLoopDetector] semantic evaluation failed "
                "member=%s error_type=%s total_ms=%d consecutive_failures=%d",
                member,
                type(exc).__name__,
                total_ms,
                ch.consecutive_eval_failures,
                exc_info=True,
            )
            abnormal = False
        finally:
            stale = generation != self._generation
            if not stale and not abnormal:
                ch.eval_in_flight = False
                ch.last_evaluated_pos = trigger_buffer_len
                ch.last_evaluated_at = time.monotonic()

        if generation != self._generation:
            return

        # 推进证据（程序化）：本窗口子句键相对此前所有评估窗口的新颖度。
        # novelty 仅测字面重复度（换说法 ⇒ 全新键），语义死锁恰表现为高 novelty；
        # 首窗基线为空时恒为 1.0，故同时携带基线窗口数供复核方甄别信息量。
        window_keys = _excerpt_clause_keys(excerpt)
        novelty_baseline_windows = ch.seen_window_count
        novelty = (
            len(window_keys - ch.seen_clause_keys) / len(window_keys)
            if window_keys
            else 0.0
        )
        if window_keys:
            ch.seen_clause_keys = ch.seen_clause_keys | window_keys
            ch.seen_window_count += 1

        if not abnormal:
            return

        primary_fault = str(skill_result.get("primary_fault") or "semantic_deadlock")

        # semantic_deadlock 置信度门控（P0）：判官置信度不足的死锁判定降级为
        # 仅观察。历史误判事件中「长但有推进的思考」被误标死锁时置信度仅
        # 0.6-0.7；不门控时这些低把握判定会直接进入恢复链（软停 + 通知污染）。
        # 置信度缺失/不可解析时不门控（保持既有行为，避免拦截老版判官）。
        raw_confidence = skill_result.get("confidence")
        try:
            verdict_confidence = float(raw_confidence)
        except (TypeError, ValueError):
            verdict_confidence = None
        if (
            primary_fault == "semantic_deadlock"
            and verdict_confidence is not None
            and verdict_confidence < self._config.semantic_deadlock_min_confidence
        ):
            ch.eval_in_flight = False
            ch.last_evaluated_pos = trigger_buffer_len
            ch.last_evaluated_at = time.monotonic()
            logger.warning(
                "[LlmThinkingLoopDetector] L3 semantic_deadlock BELOW confidence "
                "gate, observe-only member=%s chunk_type=%s confidence=%.2f "
                "min_confidence=%.2f total_chars=%d novelty=%.2f has_progress=%s "
                "rationale=%s",
                member,
                chunk_type,
                verdict_confidence,
                self._config.semantic_deadlock_min_confidence,
                ch.total_length,
                novelty,
                skill_result.get("has_progress"),
                str(skill_result.get("rationale") or "")[:200],
            )
            return

        # 契约缺口兜底（事故 bf337187）：判官输出 semantic_deadlock 但缺失
        # has_progress 字段（按 SKILL.md 契约为必填）时，判决不完整——无法区分
        # 「确认无推进」与「未观察推进」。高置信误判案（0.85-0.9）凭缺失字段
        # 绕过豁免与置信度门控直接软停（fail-closed 必杀）。契约规定死锁的
        # 定义即无推进，缺该字段时宁可降级 observe-only 等待下一次完整判决，
        # 也不凭不完整判决杀死健康会话；窗口随后续增量继续送判，无漏检放大。
        if (
            primary_fault == "semantic_deadlock"
            and self._config.semantic_deadlock_missing_progress_observe_only
            and skill_result.get("has_progress") is None
        ):
            ch.eval_in_flight = False
            ch.last_evaluated_pos = trigger_buffer_len
            ch.last_evaluated_at = time.monotonic()
            logger.warning(
                "[LlmThinkingLoopDetector] L3 semantic_deadlock MISSING "
                "has_progress (incomplete verdict), observe-only "
                "member=%s chunk_type=%s confidence=%s "
                "total_chars=%d novelty=%.2f rationale=%s",
                member,
                chunk_type,
                skill_result.get("confidence"),
                ch.total_length,
                novelty,
                str(skill_result.get("rationale") or "")[:200],
            )
            return

        # 推进豁免（overthinking + semantic_deadlock）：有推进证据且未超上限
        # → 仅观察，不软停。对 semantic_deadlock 而言，判官标死锁但程序化证据
        # （has_progress + novelty 双门控）显示有推进，即为误判的强信号。
        if primary_fault in ("overthinking", "semantic_deadlock") and self._exempt_progress(
            ch, skill_result, novelty, fault=primary_fault,
        ):
            ch.progress_exempt_count += 1
            ch.eval_in_flight = False
            ch.last_evaluated_pos = trigger_buffer_len
            ch.last_evaluated_at = time.monotonic()
            logger.warning(
                "[LlmThinkingLoopDetector] L3 %s EXEMPTED (progress) "
                "member=%s chunk_type=%s exempt=%d/%d "
                "total_chars=%d novelty=%.2f has_progress=%s confidence=%s",
                primary_fault,
                member,
                chunk_type,
                ch.progress_exempt_count,
                self._config.overthinking_progress_exempt_max,
                ch.total_length,
                novelty,
                skill_result.get("has_progress"),
                skill_result.get("confidence"),
            )
            return

        ch.detection_latched = True
        logger.warning(
            "[LlmThinkingLoopDetector] L3 semantic ANOMALY DETECTED "
            "member=%s skill=%s "
            "total_chars=%d incremental_chars=%d "
            "primary_fault=%s confidence=%s "
            "thinking_excerpt=%s rationale=%s",
            member,
            detection_skill,
            ch.total_length,
            len(excerpt),
            primary_fault,
            skill_result.get("confidence"),
            _truncate_snippet(excerpt),
            str(skill_result.get("rationale") or "")[:200],
        )
        anomaly = self._build_anomaly(
            AnomalyKind.LLM_THINKING_DEAD_LOOP,
            Severity.HIGH,
            member,
            {
                "mode": "plan_execution_loop_lock",
                "channel": "plan_execution",
                "recovery_profile": "thinking_loop_plan_exec",
                "chunk_type": chunk_type,
                "buffer_len": ch.total_length,
                "incremental_len": len(excerpt),
                "thinking_excerpt": excerpt,
                "scanned_text": ch.buffer,
                "skill_name": detection_skill,
                "fault_domain": FAULT_DOMAIN_LLM_THINKING_LOOP,
                "stream_chunk_keep_len": 0,
                "primary_fault": primary_fault,
                "skill_has_progress": skill_result.get("has_progress"),
                "progress_novelty": round(novelty, 4),
                "progress_novelty_baseline_windows": novelty_baseline_windows,
                "progress_exempt_count": ch.progress_exempt_count,
                "skill_rationale": str(skill_result.get("rationale") or ""),
                "skill_confidence": skill_result.get("confidence"),
            },
        )
        handler = self._async_recovery_handler
        if handler is None:
            ch.eval_in_flight = False
            return
        try:
            await handler(anomaly, chunk_type)
        except Exception:
            logger.warning(
                "[LlmThinkingLoopDetector] async recovery failed member=%s",
                member,
                exc_info=True,
            )
            ch.eval_in_flight = False

    def _exempt_progress(
        self,
        ch: _PlanExecutionChannel,
        skill_result: dict[str, Any],
        novelty: float,
        *,
        fault: str = "overthinking",
    ) -> bool:
        """判断 overthinking / semantic_deadlock 判定是否可按「有推进」豁免软停。

        双重门控：评审技能显式 ``has_progress``（SKILL.md 契约——overthinking 与
        semantic_deadlock 均必填，判官须如实输出推进观察，即使与死锁判定矛盾）
        + 窗口子句新颖度程序化证据；并受连续豁免次数与累计字符上限约束
        （防伪推进/无界发散）。
        对 semantic_deadlock：判官标死锁但程序化证据显示有推进，说明判定
        自相矛盾（死锁的定义即无推进），按误判豁免。
        fail-safe：老版判官对 deadlock 不输出 has_progress（旧契约）时本方法
        返回 False 不豁免，由置信度门控兜底。
        """
        cfg = self._config
        if fault == "semantic_deadlock":
            if not cfg.semantic_deadlock_progress_exempt:
                return False
        elif not cfg.overthinking_progress_exempt:
            return False
        if cfg.overthinking_progress_exempt_max <= 0:
            return False
        if ch.progress_exempt_count >= cfg.overthinking_progress_exempt_max:
            return False
        if (
            cfg.overthinking_progress_exempt_max_chars > 0
            and ch.total_length >= cfg.overthinking_progress_exempt_max_chars
        ):
            return False
        has_progress_raw = skill_result.get("has_progress")
        has_progress = has_progress_raw is True or (
            isinstance(has_progress_raw, str)
            and has_progress_raw.strip().lower() == "true"
        )
        if not has_progress:
            return False
        return novelty >= cfg.overthinking_progress_min_novelty

    @staticmethod
    def _build_anomaly(
        kind: AnomalyKind,
        severity: Severity,
        member: str,
        evidence: dict[str, Any],
    ) -> Anomaly:
        return Anomaly(
            detector="llm_thinking_loop",
            kind=kind,
            severity=severity,
            member_name=member,
            summary=f"{kind.value} ({evidence.get('mode', '?')})",
            evidence=evidence,
        )
