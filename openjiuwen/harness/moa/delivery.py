# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exactly-once admission of automatic advice into ordinary conversation history."""

from __future__ import annotations

from typing import Any

from openjiuwen.core.foundation.llm.schema.message import UserMessage
from openjiuwen.harness.moa.evidence import REFERENCE_METADATA, reference_metadata
from openjiuwen.harness.moa.state import MoAState
from openjiuwen.harness.prompts.moa import render_reference_proposals


async def deliver_history(state: MoAState, context: Any) -> None:
    """Commit before the final context window is assembled, never on a request copy."""
    store = state.proposals
    batch = store.active
    epoch = store.epoch
    if not state.persist_reference_proposals or not state.accepts_result(epoch):
        return
    if batch is None or not batch.sources:
        return
    if batch.delivery_id in store.delivered:
        return
    # A context event may raise after admission. Consult history before retrying.
    if any(message.metadata.get(REFERENCE_METADATA) == batch.delivery_id for message in context.get_messages()):
        store.delivered.add(batch.delivery_id)
        return
    content = render_reference_proposals(
        ((source.index, source.text) for source in batch.sources),
        sum(len(source.text) for source in batch.sources),
    )
    await context.add_messages(UserMessage(content=content, metadata=reference_metadata(batch.delivery_id)))
    store.delivered.add(batch.delivery_id)
