# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Strict quality decoding and bounded, independently scored reference batches."""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import dataclass
from typing import Any, Literal

from openjiuwen.core.common.logging import agent_logger
from openjiuwen.core.foundation.llm.system_one import ScoreAnswer, SystemOneResponse
from openjiuwen.harness.moa.config import JevConfig
from openjiuwen.harness.moa.state import MoAState, ProposalSource
from openjiuwen.harness.moa.verifier.redaction import redact
from openjiuwen.harness.prompts.moa_jev import build_proposal_question

MAX_REQUEST_CHARS = 60_000
MAX_CONCURRENT_BATCHES = 2


def decode_quality(answer: Any) -> float:
    """Validate a 0/1/2 distribution before computing normalized quality."""
    if not isinstance(answer, ScoreAnswer):
        raise ValueError("invalid_score_answer")
    probabilities = answer.probabilities
    if not isinstance(probabilities, dict) or set(probabilities) != {"0", "1", "2"}:
        raise ValueError("invalid_score_levels")
    if not isinstance(answer.legend, dict) or set(answer.legend) != {"0", "1", "2"}:
        raise ValueError("invalid_score_levels")
    for value, maximum in [(answer.score, 2), (answer.confidence, 1), *[(p, 1) for p in probabilities.values()]]:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= maximum:
            raise ValueError("invalid_score_value")
        if not math.isfinite(value):
            raise ValueError("invalid_score_value")
    expected = probabilities["1"] + 2 * probabilities["2"]
    quality = probabilities["2"] + 0.5 * probabilities["1"]
    if (
        abs(math.fsum(probabilities.values()) - 1) > 0.02 + 1e-12
        or abs(answer.score - expected) > 0.03 + 1e-12 or not 0 <= quality <= 1
    ):
        raise ValueError("invalid_score_distribution")
    return quality


@dataclass(frozen=True)
class ScoredProposals:
    sources: tuple[ProposalSource, ...]
    action: Literal["replace", "clear", "retain"]
    filtered_count: int = 0
    failure_count: int = 0


def proposal_request(config: JevConfig, evidence: dict[str, Any], sources: list[ProposalSource]) -> dict[str, Any]:
    """Build the same complete JSON shape sent by the System One client."""
    questions = {}
    for source in sources:
        key = f"reference-{source.index}"
        questions[key] = build_proposal_question(key).model_dump(exclude_none=True)
    state = {
        "user_input": evidence["user_input"],
        "recent_messages": evidence["recent_messages"],
        "proposals": {f"reference-{source.index}": redact(source.text) for source in sources},
    }
    if evidence.get("consultation_question") is not None:
        state["consultation_question"] = redact(evidence["consultation_question"])
    return {
        "model": config.client.model_name,
        "state": state,
        "questions": questions,
    }


async def score_proposals(
    config: JevConfig, state: MoAState, evidence: dict[str, Any], sources: tuple[ProposalSource, ...], *, epoch: int,
) -> ScoredProposals:
    """Filter and rank whole proposals under one deadline, retaining partial successes."""
    if not sources:
        return ScoredProposals((), "retain")
    deadline = time.monotonic() + config.timeout
    batches: list[list[ProposalSource]] = []
    pending: list[ProposalSource] = []
    scores: dict[int, float] = {}

    def fits(items: list[ProposalSource]) -> bool:
        wire = proposal_request(config, evidence, items)
        return len(json.dumps(wire, ensure_ascii=False, separators=(",", ":"), allow_nan=False)) <= MAX_REQUEST_CHARS

    for source in sources:
        if time.monotonic() >= deadline:
            break
        if not fits([source]):
            continue
        if pending and not fits([*pending, source]):
            batches.append(pending)
            pending = []
        pending.append(source)
    if pending:
        batches.append(pending)
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_BATCHES)

    async def score_batch(batch: list[ProposalSource]) -> None:
        async with semaphore:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not state.accepts_result(epoch):
                return
            request = proposal_request(config, evidence, batch)
            questions = {key: build_proposal_question(key) for key in request["questions"]}
            state.proposal_score_calls += 1
            response = None
            try:
                response = await config.client.system_one(
                    state=request["state"], questions=questions, request_timeout=remaining,
                )
            except Exception as error:
                agent_logger.warning(
                    "MoA proposal scoring failed: invoke=%s error_type=%s",
                    state.invoke_id, type(error).__name__,
                )
            if not state.accepts_result(epoch) or not isinstance(response, SystemOneResponse):
                return
            for source in batch:
                try:
                    quality = decode_quality(response.answers.get(f"reference-{source.index}"))
                except (ValueError, AttributeError, TypeError):
                    continue
                scores[source.index] = quality

    tasks = [asyncio.create_task(score_batch(batch)) for batch in batches]
    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            await asyncio.gather(*tasks)
    except TimeoutError:
        pass
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    selected = tuple(sorted(
        (source for source in sources if scores.get(source.index, -1) >= config.proposal_score_threshold),
        key=lambda source: (-scores[source.index], source.index),
    ))
    action = "replace" if selected else "clear" if len(scores) == len(sources) else "retain"
    return ScoredProposals(selected, action, len(scores) - len(selected), len(sources) - len(scores))
