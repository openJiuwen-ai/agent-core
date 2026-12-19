# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Delivery through public streaming and restored conversation contexts."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.context_engine import ContextEngineConfig
from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.session.agent import Session
from openjiuwen.harness.moa import JevConfig, MoAConfig
from openjiuwen.harness.moa.consultation import prepare_reference
from openjiuwen.harness.moa.proposal import ProposalModel
from openjiuwen.harness.moa.delivery import deliver_history
from openjiuwen.harness.moa.evidence import MESSAGE_ID, REFERENCE_METADATA, build_jev_state, text_content
from openjiuwen.harness.moa.state import MoAState, ProposalBatch, ProposalSource, ProposalStore, active_moa
from openjiuwen.harness.rails.moa_rail import MoARail
from tests.unit_tests.harness.moa.helpers import Echo, agent, consult_call, model, primary
from tests.unit_tests.harness.moa.test_moa_jev import _config, _reference, _scores, _scoring_client, _step


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("persist", [True, False])
async def test_streaming_delivery_and_context_state_restore(active, persist):
    client = _scoring_client()
    reference = _reference("verify idempotency")
    main = model()
    requests = []
    responses = [_step(1), consult_call() if active else _step(2), AssistantMessage(content="done")]

    async def stream(messages, **kwargs):
        requests.append(deepcopy(messages))
        response = responses.pop(0)
        yield AssistantMessageChunk(content=response.content, tool_calls=response.tool_calls)

    main.stream = stream
    deep = agent(main, MoAConfig(
        reference_models=(reference,), mode="jev_routed", persist_reference_proposals=persist,
        jev=JevConfig(client=client, interval=2),
    ), tools=[Echo()])
    session = Session(card=deep.card)
    chunks = [chunk async for chunk in deep.stream("repair requests", session=session)]
    assert chunks and not responses
    delivery = [m for m in requests[-1] if "<reference_proposals>" in str(m.content)]
    assert len(delivery) == 1
    assert delivery[0].role == ("tool" if active and persist else "user")
    assert bool(delivery[0].metadata.get("transient")) is not persist
    context = deep.react_agent.context_engine.get_context(session_id=session.get_session_id())
    restored = SessionModelContext("restored", "other", ContextEngineConfig(), history_messages=[])
    restored.load_state({"restored": deepcopy(context.save_state())})
    saved = [m for m in restored.get_messages() if m.metadata.get(REFERENCE_METADATA)]
    assert len(saved) == (1 if persist else 0)
    if saved:
        assert saved[0].model_dump() == delivery[0].model_dump()
    assert "verify idempotency" not in str(build_jev_state(restored.get_messages(), 5, "repair requests"))
    assert client.system_one.await_count == (1 if active else 2)


@pytest.mark.asyncio
async def test_automatic_delivery_is_idempotent_after_admission_error():
    store = ProposalStore(active=ProposalBatch((ProposalSource(1, "accepted"),), (object(), 2)))
    state = MoAState(proposals=store, persist_reference_proposals=True)
    messages = []

    async def admit(message):
        messages.append(message)
        raise RuntimeError("event after append")

    context = SimpleNamespace(get_messages=lambda: messages, add_messages=AsyncMock(side_effect=admit))
    with pytest.raises(RuntimeError):
        await deliver_history(state, context)
    await deliver_history(state, context)
    context.add_messages.assert_awaited_once()
    assert store.active.delivery_id in store.delivered
    store.close("new task")
    await deliver_history(state, context)
    assert len(messages) == 1


@pytest.mark.asyncio
async def test_empty_automatic_batch_never_adds_a_history_message():
    state = MoAState(
        proposals=ProposalStore(active=ProposalBatch((), (object(), 2))),
        persist_reference_proposals=True,
    )
    context = SimpleNamespace(get_messages=lambda: [], add_messages=AsyncMock())

    await deliver_history(state, context)

    context.add_messages.assert_not_awaited()
    assert not state.proposals.delivered


@pytest.mark.asyncio
async def test_empty_automatic_batch_never_adds_a_temporary_message():
    key = (object(), 2)
    state = MoAState(proposals=ProposalStore(active=ProposalBatch((), key)), active_key=key)
    main = _reference("continue")
    messages = [UserMessage(content="original task")]
    token = active_moa.set(state)
    try:
        await ProposalModel(main).invoke(messages=messages)
    finally:
        active_moa.reset(token)
    assert main.invoke.await_args.kwargs["messages"] == messages


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [True, False])
@pytest.mark.parametrize("delivery", ["automatic", "tool"])
async def test_clear_retires_pending_advice_at_next_decision_and_preserves_history(persist, delivery):
    client = _scoring_client()
    client.system_one.side_effect = [_scores({"reference-1": 0.9}), _scores({"reference-1": 0.1})]
    reference = _reference()
    reference.invoke.side_effect = [
        AssistantMessage(content="pending advice"),
        AssistantMessage(content="rejected advice"),
    ]
    origin = (object(), 1)
    target = (origin[0], 2)
    previous = ProposalBatch((ProposalSource(1, "previous accepted advice"),), origin)
    store = ProposalStore(active=previous)
    state = MoAState(
        active_key=origin, problem="task", proposals=store, persist_reference_proposals=persist,
    )
    history = [UserMessage(content="already saved history")]
    before = [message.model_dump() for message in history]
    context = SimpleNamespace(get_messages=lambda: history, add_messages=AsyncMock())
    config = MoAConfig(
        reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client),
        persist_reference_proposals=persist,
    )

    accepted = await prepare_reference(config, state, history, target)
    assert accepted.sources
    assert store.ready.sources[0].text == "pending advice"
    cleared = await prepare_reference(config, state, history, target, delivery=delivery)
    assert cleared.action == "clear"
    assert store.ready is not None and not store.ready.sources
    store.activate(origin)
    assert store.active is previous
    store.activate(target)
    assert store.active is store.ready is None
    await deliver_history(state, context)

    context.add_messages.assert_not_awaited()
    assert [message.model_dump() for message in history] == before


@pytest.mark.parametrize("content, expected", [
    (None, ""),
    ("plain text", "plain text"),
    (["first", {"type": "text", "text": "second"}, {"type": "thinking", "text": "hidden"},
      {"type": "text", "text": None}], "first\nsecond"),
])
def test_text_content_accepts_empty_legacy_content_and_keeps_visible_parts(content, expected):
    assert text_content(content) == expected


@pytest.mark.asyncio
async def test_original_input_binding_keeps_later_steering_in_scoring_evidence():
    from openjiuwen.core.single_agent.rail.base import ModelCallInputs

    messages = [
        UserMessage(content="original task", metadata={MESSAGE_ID: "original"}),
        UserMessage(content="later steering input", metadata={MESSAGE_ID: "steering"}),
    ]
    state = MoAState(
        proposals=ProposalStore(user_input="original task"), persist_reference_proposals=True,
    )
    main = model()
    owner = SimpleNamespace(get_llm=lambda: main, set_llm=lambda value: None)
    ctx = SimpleNamespace(
        extra={}, agent=owner, context=SimpleNamespace(get_messages=lambda: messages),
        inputs=ModelCallInputs(messages=messages, react_iteration=1),
    )
    rail = MoARail(_config(_scoring_client()))
    rail._validate_skill_callback = AsyncMock()
    token = active_moa.set(state)
    try:
        await rail.before_model_call(ctx)
    finally:
        active_moa.reset(token)

    evidence = build_jev_state(
        messages, 5, state.proposals.user_input, input_message_id=state.proposals.input_message_id,
    )
    assert state.proposals.input_message_id == "original"
    assert evidence["user_input"] == "original task"
    assert evidence["recent_messages"] == [{"role": "user", "content": "later steering input"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [True, False])
@pytest.mark.parametrize("outcome", ["empty", "filtered", "reference_failed", "scoring_failed"])
async def test_passive_consultation_without_advice_keeps_the_primary_context_quiet(persist, outcome):
    client = _scoring_client(proposals={"reference-1": 0.2})
    reference = _reference("" if outcome == "empty" else "unused candidate")
    if outcome == "reference_failed":
        reference.invoke.side_effect = RuntimeError("private reference failure")
    if outcome == "scoring_failed":
        async def score(*, questions, **kwargs):
            if "execution_quality" in questions:
                return _scores({"execution_quality": 0.35})
            raise RuntimeError("private scoring failure")
        client.system_one.side_effect = score
    main = primary(_step(1), AssistantMessage(content="continue the task"))
    deep = agent(main, MoAConfig(
        reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client, interval=1),
        persist_reference_proposals=persist,
    ), tools=[Echo()])
    await deep.invoke("repair duplicate requests", session=Session(card=deep.card))
    messages = main.invoke.await_args.kwargs["messages"]
    assert [message.content for message in messages if message.role == "user"] == ["repair duplicate requests"]
    assert not any(message.metadata.get(REFERENCE_METADATA) for message in messages)
    assert "unused candidate" not in str(messages)
    assert main.invoke.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [True, False])
@pytest.mark.parametrize("outcome", ["empty", "reference_failed", "scoring_failed"])
async def test_empty_or_unavailable_refresh_preserves_previous_advice(persist, outcome):
    client = _scoring_client()
    reference = _reference()
    later = "" if outcome == "empty" else "new unverified advice"
    reference.invoke.side_effect = [
        AssistantMessage(content="previous accepted advice"),
        RuntimeError("private failure") if outcome == "reference_failed" else AssistantMessage(content=later),
    ]
    proposal_calls = 0

    async def score(*, questions, **kwargs):
        nonlocal proposal_calls
        if "execution_quality" in questions:
            return _scores({"execution_quality": 0.35})
        proposal_calls += 1
        if proposal_calls == 2:
            raise RuntimeError("private scoring failure")
        return _scores({"reference-1": 0.9})

    client.system_one.side_effect = score
    main = primary(_step(1), _step(2), AssistantMessage(content="continue the task"))
    deep = agent(main, MoAConfig(
        reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client, interval=1),
        persist_reference_proposals=persist,
    ), tools=[Echo()])
    await deep.invoke("repair duplicate requests", session=Session(card=deep.card))
    messages = main.invoke.await_args.kwargs["messages"]
    advice = [message for message in messages if "<reference_proposals>" in str(message.content)]
    assert len(advice) == 1
    assert "previous accepted advice" in advice[0].content
    assert "new unverified advice" not in str(messages)
    assert "private failure" not in str(messages)


@pytest.mark.asyncio
async def test_scores_keep_same_evidence_when_live_history_changes_during_reference():
    from openjiuwen.harness.moa.state import active_moa

    client = _scoring_client()
    reference = _reference("check retries")

    async def generate(**kwargs):
        context = active_moa.get().context
        await context.add_messages(UserMessage(content="later live evidence"))
        return AssistantMessage(content="check retries")

    reference.invoke.side_effect = generate
    deep = agent(primary(_step(1), AssistantMessage(content="done")),
                 _config(client, reference, interval=1), tools=[Echo()])
    await deep.invoke("original task", session=Session(card=deep.card))
    execution, proposal = [call.kwargs["state"] for call in client.system_one.await_args_list]
    assert execution == {key: proposal[key] for key in execution}
    assert "later live evidence" not in str(proposal)


@pytest.mark.asyncio
async def test_proposal_scoring_redacts_copy_without_rewriting_delivery():
    from openjiuwen.harness.moa.verifier.jev_verifier.scoring import score_proposals

    text = "check Authorization: Bearer synthetic-secret"
    client = _scoring_client()
    sources = (ProposalSource(1, text),)
    result = await score_proposals(JevConfig(client=client), MoAState(),
                                   {"user_input": "task", "recent_messages": []}, sources, epoch=0)
    assert "synthetic-secret" not in str(client.system_one.await_args.kwargs["state"])
    assert result.sources[0].text == text


@pytest.mark.asyncio
async def test_execution_preparation_time_counts_toward_deadline(monkeypatch):
    from openjiuwen.harness.moa.verifier.jev_verifier.verifier import decide_reference

    client = _scoring_client()
    monkeypatch.setattr("openjiuwen.harness.moa.verifier.jev_verifier.verifier.time.monotonic", lambda: 40.0)
    state = MoAState()
    assert await decide_reference(JevConfig(client=client), state, [], started=1.0) is None
    client.system_one.assert_not_awaited()
    assert state.jev_calls == 1 and state.last_jev_reason == "jev_timeout"
