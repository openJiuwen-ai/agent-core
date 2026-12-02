# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded execution-quality checkpoints using the shared consultation evidence."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from openjiuwen.core.common.logging import agent_logger
from openjiuwen.core.foundation.llm.schema.message import BaseMessage
from openjiuwen.core.foundation.llm.system_one import SystemOneResponse
from openjiuwen.harness.moa.config import JevConfig
from openjiuwen.harness.moa.evidence import build_jev_state
from openjiuwen.harness.moa.state import MoAState
from openjiuwen.harness.moa.verifier.jev_verifier.scoring import decode_quality
from openjiuwen.harness.prompts.moa_jev import build_jev_question

_QUESTION_KEY = "execution_quality"


def _decode_decision(response: SystemOneResponse, threshold: float = 0.5) -> bool:
    if not isinstance(response, SystemOneResponse):
        raise ValueError("invalid_jev_response")
    return decode_quality(response.answers.get(_QUESTION_KEY)) < threshold


async def decide_reference(
    config: JevConfig, state: MoAState, messages: list[BaseMessage], agent: Any = None, session: Any = None,
    *, evidence: dict[str, Any] | None = None, started: float | None = None,
) -> bool | None:
    """Spend one execution check; unavailable scores continue the primary model."""
    epoch = state.proposals.epoch
    if not state.accepts_result(epoch):
        return None
    state.last_jev_decision = None
    state.last_execution_score = None
    if config.max_jev_calls is not None and state.jev_calls >= config.max_jev_calls:
        state.last_jev_reason = "decision_budget_exhausted"
        return None
    if config.max_reference_calls is not None and state.reference_calls >= config.max_reference_calls:
        state.last_jev_reason = "reference_budget_exhausted"
        return None
    state.jev_calls += 1
    started = time.monotonic() if started is None else started
    try:
        remaining = config.timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError()
        async with asyncio.timeout(remaining):
            payload = evidence if evidence is not None else build_jev_state(
                messages, config.recent_messages, state.proposals.user_input or state.problem,
                input_message_id=state.proposals.input_message_id,
            )
            remaining = config.timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError()
            response = await config.client.system_one(
                state=payload, questions={_QUESTION_KEY: build_jev_question()},
                request_timeout=remaining,
            )
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        reason = "jev_timeout"
    except Exception:
        reason = "jev_request_failed"
    else:
        try:
            if not isinstance(response, SystemOneResponse):
                raise ValueError("invalid_jev_response")
            quality = decode_quality(response.answers.get(_QUESTION_KEY))
        except (ValueError, AttributeError, TypeError):
            reason = "invalid_jev_response"
        else:
            if not state.accepts_result(epoch):
                return None
            state.last_execution_score = quality
            state.last_jev_decision = quality < config.execution_score_threshold
            reason = "consult" if state.last_jev_decision else "continue"
    if not state.accepts_result(epoch):
        return None
    state.last_jev_reason = reason
    agent_logger.info(
        "MoA execution score: invoke=%s checkpoint=%s calls=%s quality=%s reason=%s duration_ms=%s",
        state.invoke_id, state.completed_turns, state.jev_calls, state.last_execution_score, reason,
        round((time.monotonic() - started) * 1000, 3),
    )
    return state.last_jev_decision
