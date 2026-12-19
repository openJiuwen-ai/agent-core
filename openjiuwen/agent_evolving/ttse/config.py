# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TTSE configuration.

A single dataclass that mirrors the constants of the original TTSE
``config.py`` (paths, retrieval/dedup knobs) so a DeepAgent can opt
into Two-Track Self-Evolution via ``DeepAgentConfig.ttse_config``.

Unlike the file-global constants in the reference, every knob lives here and is
passed explicitly to :class:`TTSERail`, keeping the feature off by default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from openjiuwen.agent_evolving.optimizer.llm_resilience import LLMInvokePolicy
from openjiuwen.agent_evolving.optimizer.skill_call.experience_optimizer import (
    GENERATE_RECORDS_LLM_POLICY,
)
from openjiuwen.core.memory.lite.embeddings import EmbeddingProvider

CONSULT_RETRIEVE_MODES = ("hybrid", "embed", "bm25")
ConsultRetrieveMode = Literal["hybrid", "embed", "bm25"]


def normalize_ttse_trigger_mode(value: Any) -> str:
    """Return ``invoke`` or ``review``. Unknown values stay on the review path."""
    raw = str(value or "").strip().lower()
    if raw == "invoke":
        return "invoke"
    return "review"


def normalize_consult_retrieve_mode(value: Any) -> ConsultRetrieveMode:
    """Map yaml/config text to a scoring mode; unknown values become hybrid."""
    raw = str(value or "").strip().lower()
    if raw in CONSULT_RETRIEVE_MODES:
        return raw  # type: ignore[return-value]
    return "hybrid"


@dataclass
class TTSEConfig:
    """Configuration for the TTSE rail (FACT + TIP dual-track self-evolution).

    Attributes:
        store_path: JSON path for the shared FACT/TIP bank (created on first write).
        embedding: Optional embedding provider. When set, induction dedup and
            Auto-dream soft clustering use cosine similarity. When ``None``
            (or embedding fails), induction dedup falls back to substring
            matching; Auto-dream merge uses LLM Phase1/Phase2 clustering when
            ``dream_llm_cluster_enabled`` is True. FACT/TIP are disclosed
            via ``ttse_consult``, not dumped into the system prompt.
            Semantic dedup / consult recall scan the in-memory bank in O(n)
            without a fixed record-count cap. After the process-local
            embedding cache is warm this is CPU cosine only; a cold bank is
            filled with batched ``embed_documents`` (not one RPC per row).
            Dedup/dream still scan the in-memory bank at this n. ``ttse_consult``
            ranks from persisted BM25 sidecars plus Chroma HNSW when embeddings
            exist. The same provider is reused for BM25+embedding hybrid recall;
            missing/failed embedding degrades to BM25. Callers typically construct
            ``OpenAICompatibleEmbeddingProvider(api_key=..., base_url=..., model=...)``
            (e.g. Huawei MaaS ``bge-m3`` at ``https://api.modelarts-maas.com/v1``)
            and assign it here; do not put raw url/key strings on TTSEConfig.
        embedding_max_rps: Max embedding API calls per second (cache misses
            only, including each ``embed_documents`` chunk). Default ``4.0``
            matches ModelArts rate limits. ``<= 0`` disables throttling.
        dedup_threshold: Cosine threshold above which two rules are treated as
            duplicates during induction. Only used when ``embedding`` is set.
        traj_char_budget: Max chars of trajectory text fed to the induce prompt.
            ``None`` or ``<= 0`` means no truncation. When set, overflow keeps
            the tail (actions/observations), not the USER head.
        inject_enabled: Inject catalog guidance into the system prompt and
            expose ``ttse_consult``. The category listing is trailed as a
            prompt attachment; FACT/TIP bodies are not dumped into P:45.
        evolve_enabled: Allow FACT/TIP induction. With ``trigger_mode="review"``
            the rail self-checks on the task loop and writes the bank when the
            model commits. With ``trigger_mode="invoke"`` induction still runs
            after each invoke.
        trigger_mode: ``review`` (default) inserts a periodic task-loop
            self-check and does not induce on ``after_invoke``. ``invoke``
            keeps the historical every-invoke induction path.
        trajectory_export_enabled: Opt-in snapshot of invoke messages for bench
            post-score induction. Default ``False``; production must leave this
            off. Independent of ``evolve_enabled``.
        trajectory_export_path: Destination JSON path when export is enabled.
            Empty falls back to env ``TTSE_TRAJECTORY_EXPORT_PATH``.
        success_threshold: Score >= this counts as success (Slice 3 gating).
        induce_llm_policy: LLM invocation policy for induce/blame/synthesize.
        batch_size: Cost-amortization knob. When > 1, per-task observations are
            buffered and induced together via ONE ``induce_batch`` LLM call every
            ``batch_size`` tasks (blame/retire still run per failed task). 1 =
            induce on every task (default, the reference's per-task mode).
        batch_traj_budget: Per-task trajectory chars kept in the batch buffer.
            ``None`` or ``<= 0`` means keep the full trajectory from the induce
            flatten. When set, each task's excerpt is capped before the batch
            induce call.
        consult_max_chars / consult_max_rules: Truncation for ``ttse_consult``.
        consult_top_k: Per-track FACT/TIP hit count for ``ttse_consult`` (not a
            tool argument; change this config to tune recall size).
        consult_retrieve_mode: Scoring path for ``ttse_consult`` when the pool
            is larger than ``consult_top_k``: ``hybrid`` (BM25+ANN RRF, default),
            ``embed`` (ANN first), or ``bm25`` (keywords only). Empty pool,
            ``pool <= top_k``, empty query, and no-score dumps still apply.
            BM25 sidecars always score; embedding miss/fail falls back to BM25.
        consult_rrf_k: RRF constant for BM25+embedding fusion (KB hybrid uses 60).
        inject_persist_min_secs / inject_persist_min_hits: Consult hits refresh
            ``last_injected_at`` / ``inject_hits`` in memory immediately.
            Those clocks are written on every bank save (add/retire/delete/
            dream) and also on a debounced inject flush: after this many
            seconds since the last save, or this many unsaved injects,
            whichever comes first. Restarts inside that window can still
            drop unsaved clocks; TTL prune then falls back to ``created_at``.
        detect_min_tool_calls: Min tool calls in the current invoke before
            reply-delivery detect runs (not session-cumulative).
        detect_max_output_paths: Cap on extracted write paths fed to the Judge.
        detect_final_reply_chars: Max chars of final assistant reply fed to Judge.
        detect_llm_policy: Short policy for the one-shot reply-delivery Judge.
        dream_enabled: Run periodic Auto-dream bank hygiene.
        dream_interval: Non-follow-up task iterations required after a completed
            dream. Once reached, skipped attempts retain eligibility.
        dream_min_hours: Min hours since last successful dream.
        dream_min_rules: Skip LLM merge when facts+tips below this (prune/purge still run).
        dream_soft_lo: Cosine edge threshold for soft clustering near-duplicates
            when an embedding provider is set. Ignored on the no-embedding
            LLM clustering path.
        dream_cluster_min_size: Min cluster size to consider for merge.
        dream_max_llm_merges: Cap on per-cluster LLM merge invokes per track
            on the embedding soft-cluster path (default ``15``). Unused on the
            no-embedding LLM Phase1/Phase2 path.
        dream_merge_max_rules: Cap on rules sent to one per-cluster LLM merge
            prompt on the embedding path (highest-count kept). Soft clusters
            larger than this are truncated before the merge invoke so the
            pairwise similarity table stays bounded. Default ``20``.
        dream_category_max_rules: Cap on rules sent to LLM Phase1/Phase2
            prompts on the no-embedding path (random shuffle then take first N).
        dream_llm_cluster_enabled: When True (default) and no embedding
            provider is set, Auto-dream uses LLM Phase1/Phase2 clustering.
            When False and no embedding, merge clustering is skipped.
        dream_ttl_days: Delete rules not injected for this many days.
            Uses ``last_injected_at`` (else ``created_at``). Consult hits
            persist on the debounce described by ``inject_persist_min_secs``
            / ``inject_persist_min_hits``.
        dream_prune_enabled: Enable TTL prune pass.
        dream_purge_tips_enabled: Enable LLM form/over-generic TIP quality purge.
        dream_purge_batch_size: Max unchecked tips sent to the quality LLM per dream
            pass (one invoke). Packing also respects ``dream_purge_max_chars``.
        dream_purge_max_chars: Cumulative tip-text char budget for one quality invoke.
        dream_state_path: Optional path for dream-state.json; derived from store_path when empty.
        dream_clusters_path: Optional path for incremental LLM cluster cache;
            default ``{dirname(store_path)}/dream/dream-clusters.json``.
    """

    store_path: str = ".ttse/bank.json"
    embedding: Optional[EmbeddingProvider] = None
    embedding_max_rps: float = 4.0
    dedup_threshold: float = 0.88
    traj_char_budget: Optional[int] = None
    inject_enabled: bool = True
    evolve_enabled: bool = True
    trigger_mode: str = "review"
    trajectory_export_enabled: bool = False
    trajectory_export_path: str = ""
    success_threshold: float = 0.999
    induce_llm_policy: LLMInvokePolicy = GENERATE_RECORDS_LLM_POLICY
    batch_size: int = 1
    batch_traj_budget: Optional[int] = None
    consult_max_chars: int = 8000
    consult_max_rules: int = 40
    consult_top_k: int = 8
    consult_retrieve_mode: str = "hybrid"
    consult_rrf_k: int = 60
    inject_persist_min_secs: float = 30.0
    inject_persist_min_hits: int = 16
    detect_min_tool_calls: int = 5
    detect_max_output_paths: int = 20
    detect_final_reply_chars: int = 1500
    detect_llm_policy: LLMInvokePolicy = field(
        default_factory=lambda: LLMInvokePolicy(
            attempt_timeout_secs=30.0,
            total_budget_secs=35.0,
            max_attempts=1,
        )
    )
    # Auto-dream (bank hygiene)
    dream_enabled: bool = True
    dream_interval: int = 50
    dream_min_hours: float = 24.0
    dream_min_rules: int = 8
    dream_soft_lo: float = 0.72
    dream_cluster_min_size: int = 2
    dream_max_llm_merges: int = 15
    dream_merge_max_rules: int = 20
    dream_category_max_rules: int = 80
    dream_llm_cluster_enabled: bool = True
    dream_ttl_days: int = 90
    dream_prune_enabled: bool = True
    dream_purge_tips_enabled: bool = True
    dream_purge_batch_size: int = 100
    dream_purge_max_chars: int = 16000
    dream_state_path: str = ""
    dream_clusters_path: str = ""

    def resolved_dream_state_path(self) -> str:
        """Path for dream-state.json (same directory as the bank by default)."""
        if self.dream_state_path:
            return self.dream_state_path
        directory = os.path.dirname(self.store_path) or ".ttse"
        return os.path.join(directory, "dream-state.json")

    def resolved_dream_clusters_path(self) -> str:
        """Path for LLM-path dream-clusters.json under a ``dream/`` subdir."""
        if self.dream_clusters_path:
            return self.dream_clusters_path
        directory = os.path.dirname(self.store_path) or ".ttse"
        return os.path.join(directory, "dream", "dream-clusters.json")


__all__ = [
    "CONSULT_RETRIEVE_MODES",
    "ConsultRetrieveMode",
    "TTSEConfig",
    "normalize_consult_retrieve_mode",
    "normalize_ttse_trigger_mode",
]
