# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only fanout, proposal scoring and task-bound publication."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from openjiuwen.core.common.logging import agent_logger
from openjiuwen.core.foundation.llm.schema.message import BaseMessage, SystemMessage, UserMessage
from openjiuwen.harness.moa.config import MoAConfig
from openjiuwen.harness.moa.evidence import build_jev_state, freeze_history, text_content
from openjiuwen.harness.moa.state import (
    ConsultationResult, MoAState, ProposalBatch, ProposalSource, ReferenceGeneration, TurnKey,
)
from openjiuwen.harness.moa.verifier.jev_verifier.scoring import score_proposals
from openjiuwen.harness.prompts.moa import REFERENCE_SYSTEM_PROMPT


async def consult(config: MoAConfig, messages: list[BaseMessage]) -> ReferenceGeneration:
    """Generate every independent candidate before allocating the batch budget."""
    transcript = []
    for message in freeze_history(messages):
        text = text_content(message.content)
        calls = getattr(message, "tool_calls", None) or []
        if calls:
            text += " Actions: " + ", ".join(f"{call.name}({call.arguments[:500]})" for call in calls)
        if text:
            transcript.append(f"{message.role}: {text[:4_000]}")
    request = [
        SystemMessage(content=REFERENCE_SYSTEM_PROMPT),
        UserMessage(content="\n".join(transcript)[-16_000:]),
    ]

    async def ask(model: Any) -> str:
        response = await asyncio.wait_for(
            model.invoke(messages=request, tools=None), timeout=config.reference_timeout,
        )
        return str(response.content or "")[:config.max_reference_chars]

    results = await asyncio.gather(*(ask(model) for model in config.reference_models), return_exceptions=True)
    sources = []
    empty_count = failure_count = 0
    for index, result in enumerate(results, 1):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            failure_count += 1
            continue
        if not result.strip():
            empty_count += 1
            continue
        sources.append(ProposalSource(index=index, text=result))
    return ReferenceGeneration(tuple(sources), empty_count, failure_count)


def _trim_sources(sources: tuple[ProposalSource, ...], limit: int) -> tuple[ProposalSource, ...]:
    selected = []
    for source in sources:
        if limit <= 0:
            break
        text = source.text[:limit]
        selected.append(ProposalSource(source.index, text))
        limit -= len(text)
    return tuple(selected)


async def prepare_reference(
    config: MoAConfig, state: MoAState, messages: list[BaseMessage], target: TurnKey | None,
    *, epoch: int | None = None, evidence: dict[str, Any] | None = None,
    delivery: Literal["automatic", "tool"] = "automatic",
) -> ConsultationResult | None:
    """Spend one reference batch and publish only results belonging to this task.

    None means the shared reference budget is exhausted. Tool retries reuse
    their accepted result; internal model retries never consult again.
    """
    store = state.proposals
    epoch = store.epoch if epoch is None else epoch
    if state.proposals is not store or not state.accepts_result(epoch):
        return ConsultationResult((), 0, "retain", accepted=False)
    origin = state.active_key
    cache_key = (epoch, origin) if origin is not None else None
    if delivery == "tool" and cache_key in state.consultation_results:
        return state.consultation_results[cache_key]
    limit = config.jev.max_reference_calls if config.jev is not None else config.verifier.max_reference_calls
    if limit is not None and state.reference_calls >= limit:
        return None
    state.reference_calls += 1
    if delivery == "tool" and cache_key is not None:
        state.active_consultations.add(cache_key)
    store.issued_ticket += 1
    ticket = store.issued_ticket
    snapshot = freeze_history(messages, store)
    if config.jev is not None and evidence is None:
        evidence = build_jev_state(
            snapshot, config.jev.recent_messages, store.user_input if store.user_input is not None else state.problem,
            input_message_id=store.input_message_id,
        )
    generation = await consult(config, snapshot)
    sources = generation.sources
    if state.proposals is not store or not state.accepts_result(epoch):
        return ConsultationResult((), 0, "retain", accepted=False)
    action = "replace" if sources else "retain"
    scoring_failure_count = 0
    if config.jev is not None and sources:
        try:
            scored = await score_proposals(config.jev, state, evidence, sources, epoch=epoch)
        except asyncio.CancelledError:
            raise
        except Exception:
            scoring_failure_count = len(sources)
            sources, action = (), "retain"
        else:
            sources, action = scored.sources, scored.action
            scoring_failure_count = scored.failure_count
    if state.proposals is not store or not state.accepts_result(epoch) or ticket <= store.accepted_ticket:
        return ConsultationResult((), 0, "retain", accepted=False)
    result = ConsultationResult(
        _trim_sources(sources, config.max_advice_chars), generation.success_count, action,
        reference_empty_count=generation.empty_count, reference_failure_count=generation.failure_count,
        scoring_failure_count=scoring_failure_count,
    )
    agent_logger.info(
        "MoA consultation: invoke=%s delivery=%s outcome=%s received=%s empty=%s "
        "reference_failed=%s scoring_failed=%s retained=%s",
        state.invoke_id, delivery, result.outcome, result.success_count, result.reference_empty_count,
        result.reference_failure_count, result.scoring_failure_count, len(result.sources),
    )
    # Even an accepted empty result fences older in-flight consultations.
    store.accepted_ticket = ticket
    if delivery == "tool" and cache_key is not None:
        state.consultation_results[cache_key] = result
    if target is not None and action != "retain" and not (delivery == "tool" and config.persist_reference_proposals):
        if result.sources or not config.persist_reference_proposals:
            batch = ProposalBatch(
                sources=result.sources, target=target, origin=origin, delivery_id=result.delivery_id,
            )
            if target == origin:
                store.active = batch if batch.sources else None
                store.ready = None
            else:
                store.ready = batch
    return result
