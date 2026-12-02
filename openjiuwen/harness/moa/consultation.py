# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only fanout, proposal scoring and task-bound publication."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from typing import Any, Literal
from uuid import uuid4

from openjiuwen.core.common.logging import agent_logger
from openjiuwen.core.foundation.llm.schema.message import BaseMessage, SystemMessage, UserMessage
from openjiuwen.harness.moa.config import MoAConfig
from openjiuwen.harness.moa.context import (
    ReferenceContextError, ReferenceContextSnapshot, _context_info, _current_reference_context,
    _record_context, _validate_result,
)
from openjiuwen.harness.moa.evidence import build_jev_state, freeze_history, text_content
from openjiuwen.harness.moa.state import (
    ConsultationResult, MoAState, ProposalBatch, ProposalSource, ReferenceGeneration, TurnKey,
)
from openjiuwen.harness.moa.verifier.jev_verifier.scoring import score_proposals
from openjiuwen.harness.moa.verifier.redaction import redact
from openjiuwen.harness.prompts.moa import REFERENCE_SYSTEM_PROMPT


def _legacy_request(messages: list[BaseMessage], question: str | None) -> list[BaseMessage]:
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
    if question is not None:
        request.append(UserMessage(content=question))
    return request


async def consult(
    config: MoAConfig, messages: list[BaseMessage], *,
    snapshot: ReferenceContextSnapshot | None = None, state: MoAState | None = None,
    policy_key: str = "legacy-reference-v1",
) -> ReferenceGeneration:
    """Generate every independent candidate before allocating the batch budget."""
    request = _legacy_request(messages, snapshot.question if snapshot is not None else None) if config.reference_context_builder is None else []
    store = state.proposals if state is not None else None

    async def ask(index: int, model: Any) -> str:
        model_request = request
        info = None
        builder = config.reference_context_builder
        if builder is not None:
            if snapshot is None:
                raise ReferenceContextError("missing_context_snapshot")
            local = replace(snapshot, messages=tuple(deepcopy(snapshot.messages)), reference_index=index)
            metadata = {}
            try:
                if state is not None and (state.proposals is not store or not state.accepts_result(snapshot.epoch)):
                    raise ReferenceContextError("context_epoch_expired")
                result = await builder.build(local, model)
                model_request, metadata = _validate_result(result)
                if state is not None and (state.proposals is not store or not state.accepts_result(snapshot.epoch)):
                    raise ReferenceContextError("context_epoch_expired", metadata)
                model_request = deepcopy(model_request)
                info = _context_info(local, metadata, policy_key)
            except asyncio.CancelledError:
                raise
            except ReferenceContextError as error:
                try:
                    info = _context_info(local, error.metadata, policy_key)
                except ReferenceContextError:
                    info = _context_info(local, {}, policy_key)
                _record_context(info, error.reason)
                raise
            except Exception as error:
                _record_context(_context_info(local, {}, policy_key), "context_build_failed")
                raise ReferenceContextError("context_build_failed") from error
            _record_context(info)
        token = _current_reference_context.set(info)
        try:
            response = await asyncio.wait_for(
                model.invoke(messages=model_request, tools=None), timeout=config.reference_timeout,
            )
            return str(response.content or "")[:config.max_reference_chars]
        finally:
            _current_reference_context.reset(token)

    results = await asyncio.gather(
        *(ask(index, model) for index, model in enumerate(config.reference_models, 1)), return_exceptions=True,
    )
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
    question: str | None = None,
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
    question = question.strip() if question is not None else ""
    question = question or None
    builder = config.reference_context_builder
    policy_key = builder.cache_key if builder is not None else "legacy-reference-v1"
    cache_key = (epoch, origin, question, policy_key) if origin is not None else None
    if delivery == "tool" and cache_key in state.consultation_results:
        return state.consultation_results[cache_key]
    limit = config.jev.max_reference_calls if config.jev is not None else config.verifier.max_reference_calls
    if limit is not None and state.reference_calls >= limit:
        return None
    state.reference_calls += 1
    if delivery == "tool" and cache_key is not None:
        state.active_consultations.add((epoch, origin))
    store.issued_ticket += 1
    ticket = store.issued_ticket
    captured = freeze_history(messages, store, keep_non_text=builder is not None)
    snapshot = ReferenceContextSnapshot(
        snapshot_id=uuid4().hex, messages=tuple(captured),
        user_input=store.user_input if store.user_input is not None else state.problem,
        question=question, epoch=epoch, origin=origin, target=target, invoke_id=state.invoke_id,
        input_message_id=store.input_message_id, delivery=delivery,
    )
    if config.jev is not None and evidence is None:
        evidence = build_jev_state(
            list(snapshot.messages), config.jev.recent_messages, snapshot.user_input,
            input_message_id=store.input_message_id,
        )
    elif evidence is not None:
        evidence = deepcopy(evidence)
    if config.jev is not None:
        if snapshot.question is not None:
            evidence["consultation_question"] = redact(snapshot.question)
        else:
            evidence.pop("consultation_question", None)
    generation = await consult(config, captured, snapshot=snapshot, state=state, policy_key=policy_key)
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
