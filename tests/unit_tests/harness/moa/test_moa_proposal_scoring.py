"""Proposal scoring budget, failure and snapshot contracts."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from openjiuwen.core.foundation.llm import AssistantMessage
from openjiuwen.core.foundation.llm.system_one import JevSystemOneClient
from openjiuwen.harness.moa import JevConfig, MoAConfig
from openjiuwen.harness.moa.consultation import prepare_reference
from openjiuwen.harness.moa.state import MoAState, ProposalBatch, ProposalSource, ProposalStore
from openjiuwen.harness.moa.verifier.jev_verifier.scoring import MAX_REQUEST_CHARS, score_proposals
from tests.unit_tests.harness.moa.helpers import model
from tests.unit_tests.harness.moa.test_moa_jev import _quality, _scores, _scoring_client


def _state():
    return MoAState(active_key=(object(), 1))


def _evidence():
    return {"user_input": "修复重复请求", "recent_messages": [{"role": "tool", "tool_call_id": "test", "content": "failed"}]}


@pytest.mark.parametrize("source_id", ["reference-1", "reference-3"])
def test_proposal_question_binds_the_original_source_id(source_id):
    from openjiuwen.harness.prompts.moa_jev import build_proposal_question

    question = build_proposal_question(source_id)
    wire = question.model_dump(exclude_none=True)
    assert set(wire) == {"type", "instructions", "criteria"}
    assert wire["type"] == "score" and len(wire["criteria"]) == 3
    assert f"state.proposals[{source_id!r}]" in question.instructions
    assert "{source_id" not in question.instructions
    assert [criterion.split(":", 1)[0] for criterion in question.criteria] == ["Low", "Medium", "High"]


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [None, "   ", "  Which identifier should retries reuse?  "])
async def test_consultation_question_reaches_scoring_only_when_supplied(question):
    reference = model()
    reference.invoke = AsyncMock(return_value=AssistantMessage(content="Inspect identifier reuse"))
    client = _scoring_client(proposals={"reference-1": 0.9})
    config = MoAConfig(reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client))
    state = _state()
    result = await prepare_reference(
        config, state, [], (state.active_key[0], 2), evidence=_evidence(),
        delivery="tool" if question is not None else "automatic", question=question,
    )
    assert result.sources
    payload = client.system_one.await_args.kwargs
    expected_question = question.strip() if question is not None else ""
    if expected_question:
        assert payload["state"]["consultation_question"] == expected_question
    else:
        assert "consultation_question" not in payload["state"]
    assert set(payload["questions"]) == set(payload["state"]["proposals"]) == {"reference-1"}
    assert payload["state"]["recent_messages"] == _evidence()["recent_messages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("qualities,expected,action", [
    ({"reference-1": 0.69, "reference-2": 0.70, "reference-3": 0.71}, [3, 2], "replace"),
    ({"reference-1": 0.7, "reference-2": 0.7, "reference-3": 0.7}, [1, 2, 3], "replace"),
    ({"reference-1": 0.1, "reference-2": 0.2, "reference-3": 0.3}, [], "clear"),
    ({"reference-1": 0.1}, [], "retain"),
    ({"reference-1": 0.8}, [1], "replace"),
])
async def test_filter_sort_and_partial_answer_rules(qualities, expected, action):
    state = _state()
    client = _scoring_client()
    client.system_one = AsyncMock(return_value=_scores(qualities))
    sources = tuple(ProposalSource(i, f"proposal-{i}") for i in range(1, 4))
    result = await score_proposals(JevConfig(client=client), state, _evidence(), sources, epoch=0)
    assert [source.index for source in result.sources] == expected
    assert result.action == action and state.proposal_score_calls == 1


@pytest.mark.asyncio
async def test_invalid_item_does_not_discard_valid_sibling():
    state = _state()
    client = _scoring_client()
    client.system_one = AsyncMock(return_value=_scores({
        "reference-2": _quality(0.9).model_copy(update={"confidence": float("nan")}),
        "reference-1": 0.9,
    }))
    result = await score_proposals(JevConfig(client=client), state, _evidence(),
                                   (ProposalSource(1, "one"), ProposalSource(2, "two")), epoch=0)
    assert [source.index for source in result.sources] == [1]
    assert result.action == "replace"


@pytest.mark.asyncio
async def test_wire_batches_share_evidence_and_limit_complete_json_and_concurrency():
    requests = []
    concurrent = maximum = 0

    async def handle(request):
        nonlocal concurrent, maximum
        wire_text = request.content.decode()
        assert len(wire_text) <= MAX_REQUEST_CHARS
        wire = json.loads(wire_text)
        requests.append(wire)
        concurrent += 1
        maximum = max(maximum, concurrent)
        try:
            await asyncio.sleep(0.01)
            # Response order is deliberately unrelated to configured source order.
            return httpx.Response(200, json=_scores({key: 0.9 for key in reversed(wire["questions"])}).model_dump())
        finally:
            concurrent -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = JevSystemOneClient(api_key="test", http_client=http, max_retries=0)
        sources = tuple(ProposalSource(i, '引号"\\换行\n' * 2_000) for i in range(1, 10))
        state = _state()
        evidence = _evidence()
        result = await score_proposals(JevConfig(client=client), state, evidence, sources, epoch=0)
        assert maximum == 2 and len(requests) >= 3
        assert state.proposal_score_calls == len(requests)
        assert [source.index for source in result.sources] == list(range(1, 10))
        for wire in requests:
            assert {key: wire["state"][key] for key in evidence} == evidence
            assert set(wire["state"]["proposals"]) == set(wire["questions"])


@pytest.mark.asyncio
async def test_oversized_single_candidate_fails_without_truncating_shared_evidence():
    client = _scoring_client()
    evidence = {"user_input": "x" * MAX_REQUEST_CHARS, "recent_messages": []}
    result = await score_proposals(JevConfig(client=client), _state(), evidence,
                                   (ProposalSource(1, "one"),), epoch=0)
    assert result.action == "retain"
    assert len(evidence["user_input"]) == MAX_REQUEST_CHARS
    client.system_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_candidates_skip_scoring():
    client = _scoring_client()
    assert (await score_proposals(JevConfig(client=client), _state(), _evidence(), (), epoch=0)).action == "retain"
    client.system_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_deadline_cancels_in_flight_batches_and_retains_completed_successes():
    client = _scoring_client()
    active = 0

    async def score(*, state, questions, request_timeout):
        nonlocal active
        assert 0 < request_timeout <= 0.5
        if "reference-1" in questions:
            return _scores({key: 0.9 for key in questions})
        active += 1
        try:
            await asyncio.sleep(3600)
        finally:
            active -= 1

    client.system_one.side_effect = score
    state = _state()
    sources = tuple(ProposalSource(i, "x" * 12_000) for i in range(1, 14))
    result = await score_proposals(JevConfig(client=client, timeout=0.5), state, _evidence(), sources, epoch=0)
    assert result.action == "replace"
    assert result.sources[0].index == 1
    assert len(result.sources) < len(sources) and active == 0


@pytest.mark.asyncio
async def test_batch_limit_is_applied_after_scoring_not_during_generation():
    references = []
    for text in ("first", "best", "second"):
        reference = model()
        reference.invoke = AsyncMock(return_value=AssistantMessage(content=text))
        references.append(reference)
    client = _scoring_client(proposals={"reference-1": 0.7, "reference-2": 0.9, "reference-3": 0.8})
    config = MoAConfig(reference_models=tuple(references), mode="jev_routed",
                       jev=JevConfig(client=client), max_advice_chars=7)
    state = _state()
    result = await prepare_reference(config, state, [], (state.active_key[0], 2), evidence=_evidence())
    assert [source.index for source in result.sources] == [2, 3]
    assert [source.text for source in result.sources] == ["best", "sec"]
    assert set(client.system_one.await_args.kwargs["state"]["proposals"]) == {"reference-1", "reference-2", "reference-3"}


@pytest.mark.asyncio
async def test_empty_clear_result_activates_only_at_next_decision():
    client = _scoring_client(proposals={"reference-1": 0.2})
    reference = model()
    reference.invoke = AsyncMock(return_value=AssistantMessage(content="low"))
    state = _state()
    old = ProposalBatch((ProposalSource(1, "old"),), state.active_key)
    state.proposals.active = old
    config = MoAConfig(reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client),
                       persist_reference_proposals=False)
    await prepare_reference(config, state, [], (state.active_key[0], 2), evidence=_evidence())
    state.proposals.activate(state.active_key)
    assert state.proposals.active is old
    state.proposals.activate((state.active_key[0], 2))
    assert state.proposals.active is None and state.proposals.accepted_ticket == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fence", ["invalidate", "close", "binding"])
async def test_scoring_cannot_publish_after_task_ownership_changes(fence):
    from openjiuwen.harness.moa.state import active_moa_work_binding
    started, release = asyncio.Event(), asyncio.Event()
    client = _scoring_client()

    async def score(**kwargs):
        started.set()
        await release.wait()
        return _scores({"reference-1": 0.9})

    client.system_one.side_effect = score
    reference = model()
    reference.invoke = AsyncMock(return_value=AssistantMessage(content="late"))
    state = _state()
    config = MoAConfig(reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client))
    pending = asyncio.create_task(prepare_reference(config, state, [], (state.active_key[0], 2), evidence=_evidence()))
    await asyncio.wait_for(started.wait(), 1)
    if fence == "invalidate":
        state.proposals.invalidate("steering")
    elif fence == "close":
        state.proposals.close("cancel")
    else:
        state.work_binding = "new-task"
    release.set()
    result = await pending
    assert not result.sources and state.proposals.ready is None


@pytest.mark.asyncio
async def test_active_tool_retry_reuses_scored_batch_and_budget():
    from openjiuwen.harness.moa.state import active_moa
    from openjiuwen.harness.tools.moa import ConsultReferenceModels
    from openjiuwen.core.foundation.llm import UserMessage
    reference = model()
    reference.invoke = AsyncMock(return_value=AssistantMessage(content="one"))
    client = _scoring_client()
    state = _state()
    state.completed_turns = 1
    state.baseline = [UserMessage(content="task")]
    config = MoAConfig(reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client, max_reference_calls=1))
    token = active_moa.set(state)
    try:
        tool = ConsultReferenceModels(config)
        first, second = await tool.invoke({}), await tool.invoke({})
    finally:
        active_moa.reset(token)
    assert first == second and first.data["content"]
    assert state.reference_calls == 1 and state.proposal_score_calls == 1
    reference.invoke.assert_awaited_once()
