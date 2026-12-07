# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reference consultation receipts as observed by the primary model."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
from openjiuwen.core.foundation.llm.system_one import JevSystemOneClient
from openjiuwen.core.session.agent import Session
from openjiuwen.harness.moa import JevConfig, MoAConfig
from openjiuwen.harness.moa.state import MoAState, active_moa
from openjiuwen.harness.tools.moa import ConsultReferenceModels
from tests.unit_tests.harness.moa.helpers import Echo, agent, consult_call, primary
from tests.unit_tests.harness.moa.test_moa_jev import _quality, _reference, _scores, _scoring_client, _step


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [True, False])
async def test_filtered_consultation_tells_primary_to_continue_without_troubleshooting(persist):
    client = _scoring_client(proposals={"reference-1": 0.465})
    main = primary(_step(1), consult_call(), AssistantMessage(content="continue the original task"))
    deep = agent(main, MoAConfig(
        reference_models=(_reference("candidate below the quality threshold"),),
        mode="jev_routed", jev=JevConfig(client=client), persist_reference_proposals=persist,
    ), tools=[Echo()])

    await deep.invoke("repair duplicate requests", session=Session(card=deep.card))

    messages = main.invoke.await_args.kwargs["messages"]
    receipt = next(message for message in messages if getattr(message, "tool_call_id", None) == "consult-1")
    assert "Reference consultation completed successfully." in receipt.content
    assert "Received 1 proposal(s); none passed the quality filter." in receipt.content
    assert "This is a normal outcome. Continue the original task using the existing context." in receipt.content
    assert "Do not retry or investigate configuration solely because no proposals were retained." in receipt.content
    assert "candidate below the quality threshold" not in str(messages)
    assert main.invoke.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [True, False])
@pytest.mark.parametrize("responses,scoring,qualities,expected", [
    (("", " \n"), "ok", {}, (True, "no_candidates", 0, 0, [])),
    (("candidate-one",), "ok", {"reference-1": 0.465}, (True, "filtered_out", 1, 0, [])),
    (("candidate-one",), "ok", {"reference-1": 0.7}, (True, "retained", 1, 1, [])),
    ((None,), "ok", {}, (False, "unavailable", 0, 0, ["reference"])),
    ((None, ""), "ok", {}, (False, "unavailable", 0, 0, ["reference"])),
    (("candidate-one",), "http_error", {}, (False, "unavailable", 1, 0, ["scoring"])),
    (("candidate-one",), "timeout", {}, (False, "unavailable", 1, 0, ["scoring"])),
    (("candidate-one",), "invalid", {}, (False, "unavailable", 1, 0, ["scoring"])),
    (("candidate-one",), "ok", {"unexpected": 0.9}, (False, "unavailable", 1, 0, ["scoring"])),
    (("candidate-one", None), "ok", {"reference-1": 0.9}, (True, "retained", 1, 1, ["reference"])),
    (("candidate-one", "candidate-two"), "ok", {"reference-1": 0.9},
     (True, "retained", 2, 1, ["scoring"])),
    (("candidate-one", "candidate-two"), "ok", {"reference-1": 0.2},
     (False, "unavailable", 2, 0, ["scoring"])),
    (("candidate-one", None), "http_error", {},
     (False, "unavailable", 1, 0, ["reference", "scoring"])),
])
async def test_consultation_receipt_distinguishes_empty_filtered_and_failed_results(
    persist, responses, scoring, qualities, expected,
):
    async def handle(request):
        if scoring == "http_error":
            return httpx.Response(451, json={"detail": "private-provider-detail"})
        if scoring == "timeout":
            raise httpx.ReadTimeout("private-provider-detail", request=request)
        values = qualities
        if scoring == "invalid":
            values = {"reference-1": _quality(0.9).model_copy(update={"score": 0.0})}
        return httpx.Response(200, json=_scores(values).model_dump())

    references = tuple(
        SimpleNamespace(invoke=AsyncMock(side_effect=RuntimeError("private-provider-detail")))
        if response is None else _reference(response)
        for response in responses
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = JevSystemOneClient(api_key="test-placeholder", http_client=http, max_retries=0)
        tool = ConsultReferenceModels(MoAConfig(
            reference_models=references, mode="jev_routed", jev=JevConfig(client=client),
            persist_reference_proposals=persist,
        ))
        state = MoAState(active_key=(object(), 1), completed_turns=1, baseline=[UserMessage(content="task")])
        token = active_moa.set(state)
        try:
            output = await tool.invoke({})
        finally:
            active_moa.reset(token)

    success, outcome, received, retained, stages = expected
    assert output.success is success
    assert output.data["reference_count"] == len(responses)
    assert output.data["success_count"] == received
    assert output.data["retained_count"] == retained
    assert output.data["outcome"] == outcome
    assert output.data["failure_stages"] == stages
    assert bool(output.error) is not success
    rendered = tool.render_for_llm(output)
    assert f"Retained proposals: {retained}." in rendered
    assert "private-provider-detail" not in str(output)
    assert "private-provider-detail" not in rendered
    assert ("<reference_proposals>" in rendered) is (persist and retained > 0)
    assert "candidate-two" not in rendered
    if outcome in ("no_candidates", "filtered_out"):
        assert "This is a normal outcome." in rendered
        assert "Do not retry or investigate configuration solely" in rendered
    if outcome == "unavailable":
        assert "Failed stage(s):" in rendered
        assert "this failure does not block the original task" in rendered
        assert "normal outcome" not in rendered
    if stages and retained:
        assert "partial results" in rendered
        assert "do not retry to collect every reference" in rendered


@pytest.mark.asyncio
async def test_oversized_scoring_request_is_unavailable_not_low_quality():
    client = _scoring_client()
    tool = ConsultReferenceModels(MoAConfig(
        reference_models=(_reference(),), mode="jev_routed", jev=JevConfig(client=client),
    ))
    state = MoAState(
        active_key=(object(), 1), completed_turns=1, baseline=[UserMessage(content="task")], problem="x" * 60_000,
    )
    token = active_moa.set(state)
    try:
        output = await tool.invoke({})
    finally:
        active_moa.reset(token)
    assert output.success is False
    assert output.data["outcome"] == "unavailable"
    assert output.data["failure_stages"] == ["scoring"]
    client.system_one.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fence", ["invalidate", "close", "binding"])
async def test_stale_consultation_is_not_a_successful_empty_response(fence):
    entered, release = asyncio.Event(), asyncio.Event()
    reference = _reference()

    async def answer(**kwargs):
        entered.set()
        await release.wait()
        return AssistantMessage(content="late advice")

    reference.invoke.side_effect = answer
    state = MoAState(active_key=(object(), 1), completed_turns=1, baseline=[UserMessage(content="task")])
    token = active_moa.set(state)
    try:
        tool = ConsultReferenceModels(MoAConfig(reference_models=(reference,)))
        pending = asyncio.create_task(tool.invoke({}))
        await asyncio.wait_for(entered.wait(), 1)
        if fence == "invalidate":
            state.proposals.invalidate("steering")
        elif fence == "close":
            state.proposals.close("cancel")
        else:
            state.work_binding = "another task"
        release.set()
        output = await asyncio.wait_for(pending, 1)
    finally:
        release.set()
        active_moa.reset(token)
    assert output.success is False
    assert "no longer applies" in output.error
    assert "normal outcome" not in tool.render_for_llm(output)
