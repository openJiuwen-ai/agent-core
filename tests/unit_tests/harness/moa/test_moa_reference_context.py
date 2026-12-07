# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Snapshot-bound reference construction, question identity and isolation."""

import asyncio
from copy import deepcopy
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
from openjiuwen.harness.moa import (
    JevConfig, MoAConfig, ReferenceContextBuildResult, ReferenceContextError,
    get_current_reference_context,
)
from openjiuwen.harness.moa.consultation import consult, prepare_reference
from openjiuwen.harness.moa.state import MoAState, ProposalSource, ProposalStore, active_moa
from openjiuwen.harness.moa.verifier.jev_verifier.scoring import ScoredProposals
from openjiuwen.harness.tools.moa import ConsultReferenceModels
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.rail.base import ModelCallInputs
from openjiuwen.harness.rails.moa_rail import MoARail
from tests.unit_tests.harness.moa.helpers import Echo, agent, consult_call, primary
from tests.unit_tests.harness.moa.test_moa_jev import _scoring_client, _step

pytestmark = pytest.mark.level0


def _state():
    return MoAState(
        active_key=(object(), 1), completed_turns=1, problem="original task",
        baseline=[UserMessage(content="history")], proposals=ProposalStore(user_input="original task"),
    )


def _reference(label="reference"):
    return SimpleNamespace(name=label, invoke=AsyncMock(return_value=AssistantMessage(content=f"advice-{label}")))


class _Builder:
    cache_key = "conversation-v1-budget-64000"

    def __init__(self):
        self.snapshots = []

    async def build(self, snapshot, model):
        self.snapshots.append(snapshot)
        return ReferenceContextBuildResult(
            (UserMessage(content=snapshot.user_input + "\n" + (snapshot.question or "")),),
            {"input_budget": 100, "input_count_after": 20, "count_source": "test_counter", "count_estimated": False},
        )


@pytest.mark.asyncio
async def test_failed_observation_keeps_reference_available_without_logging_private_error(monkeypatch, caplog):
    from openjiuwen.harness.moa import context

    info = context.agent_logger.info

    def observe(*args, **kwargs):
        if kwargs.get("event_type") == "moa_reference_context":
            raise RuntimeError("private observation payload")
        return info(*args, **kwargs)

    monkeypatch.setattr(context.agent_logger, "info", observe)
    reference = _reference()
    state = _state()
    target = (state.active_key[0], 2)
    config = MoAConfig(reference_models=(reference,), reference_context_builder=_Builder())
    with caplog.at_level(logging.DEBUG, logger=context.__name__):
        result = await prepare_reference(config, state, [], target)

    assert result.sources[0].text == "advice-reference"
    reference.invoke.assert_awaited_once()
    assert "error_type=RuntimeError" in caplog.text
    assert "private observation payload" not in caplog.text


@pytest.mark.asyncio
async def test_default_builder_keeps_legacy_request_and_output_limits():
    reference = _reference()
    reference.invoke.return_value = AssistantMessage(content="a" * 13000)
    generation = await consult(MoAConfig(reference_models=(reference,)), [UserMessage(content="x" * 5000)])
    messages = reference.invoke.await_args.kwargs["messages"]
    assert len(messages) == 2
    assert messages[0].role == "system"
    assert messages[1].content == "user: " + "x" * 4000
    assert generation.sources[0].text == "a" * 12000
    assert get_current_reference_context() is None


@pytest.mark.asyncio
async def test_question_and_policy_are_cache_identity_without_rewriting_body():
    builder = _Builder()
    reference = _reference()
    config = MoAConfig(reference_models=(reference,), reference_context_builder=builder)
    tool = ConsultReferenceModels(config)
    state = _state()
    token = active_moa.set(state)
    try:
        first = await tool.invoke({"question": "  first\n question  "})
        again = await tool.invoke({"question": "first\n question"})
        assert first.data["proposal_batch_id"] == again.data["proposal_batch_id"]
        await tool.invoke({"question": "different question"})
        builder.cache_key = "conversation-v2-budget-64000"
        await tool.invoke({"question": "different question"})
        await tool.invoke({"question": "  "})
        await tool.invoke({})
    finally:
        active_moa.reset(token)
    assert reference.invoke.await_count == 4
    assert state.reference_calls == 4
    assert [snapshot.question for snapshot in builder.snapshots] == [
        "first\n question", "different question", "different question", None,
    ]
    assert all(snapshot.user_input == "original task" for snapshot in builder.snapshots)
    assert all(snapshot.delivery == "tool" for snapshot in builder.snapshots)
    assert len({snapshot.snapshot_id for snapshot in builder.snapshots}) == 4


@pytest.mark.asyncio
async def test_explicit_question_reaches_builder_through_normal_agent_tool_entry():
    question_call = consult_call()
    question_call.tool_calls[0].arguments = '{"question":"Which invariant needs another test?"}'
    main = primary(_step(1), question_call, AssistantMessage(content="task complete"))
    builder = _Builder()
    deep = agent(main, MoAConfig(
        reference_models=(_reference(),), reference_context_builder=builder,
    ), tools=[Echo()])
    await deep.invoke("original task", session=Session(card=deep.card))
    assert [snapshot.question for snapshot in builder.snapshots] == ["Which invariant needs another test?"]
    assert builder.snapshots[0].user_input == "original task"
    assert main.invoke.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["automatic", "tool"])
async def test_media_survives_normal_rail_capture_and_is_previewed_before_reference(delivery):
    media = UserMessage(content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,media-sentinel"}}])
    messages = [UserMessage(content="older user")] + [AssistantMessage(content=f"text-{i}") for i in range(5)] + [media]
    original = deepcopy(messages)
    seen = []

    class Builder:
        cache_key = "media-preview-v1"

        async def build(self, snapshot, model):
            seen.append(snapshot)
            assert any(isinstance(message.content, list) for message in snapshot.messages)
            return ReferenceContextBuildResult((UserMessage(content="[non-text media placeholder]"),))

    reference = _reference()
    client = _scoring_client(execution=0.1)
    config = MoAConfig(
        reference_models=(reference,), reference_context_builder=Builder(),
        mode="jev_routed", jev=JevConfig(client=client, interval=1),
    )
    rail = MoARail(config)
    state = _state()
    context = SimpleNamespace(
        inputs=ModelCallInputs(messages=messages, response=AssistantMessage(content="primary action"), react_iteration=1),
        exception=None, context=SimpleNamespace(get_messages=lambda: messages),
    )
    token = active_moa.set(state)
    try:
        await rail.after_model_call(context)
        assert any(isinstance(message.content, list) for message in state.baseline)
        if delivery == "automatic":
            await rail.after_react_iteration(context)
        else:
            assert (await ConsultReferenceModels(config).invoke({})).success
    finally:
        active_moa.reset(token)
        await client.aclose()
    assert len(seen) == 1
    assert messages == original
    request = reference.invoke.await_args.kwargs["messages"]
    assert request[0].content == "[non-text media placeholder]"
    assert "media-sentinel" not in str(request)
    assert "image_url" not in str(request)
    for call in client.system_one.await_args_list:
        recent = call.kwargs["state"]["recent_messages"]
        assert [entry["content"] for entry in recent] == [f"text-{i}" for i in range(5)]


@pytest.mark.asyncio
async def test_question_reaches_generation_and_wire_scoring_without_mutating_inputs():
    builder = _Builder()
    reference = _reference()
    client = _scoring_client()
    config = MoAConfig(reference_models=(reference,), reference_context_builder=builder, mode="jev_routed", jev=JevConfig(client=client))
    state = _state()
    original_messages = deepcopy(state.baseline)
    evidence = {"user_input": "captured task", "recent_messages": [{"role": "user", "content": "evidence"}]}
    original_evidence = deepcopy(evidence)
    try:
        for question in ["  first question  ", "first question", "different question"]:
            await prepare_reference(
                config, state, state.baseline, (state.active_key[0], 2),
                delivery="tool", question=question, evidence=evidence,
            )
    finally:
        await client.aclose()
    assert [snapshot.question for snapshot in builder.snapshots] == ["first question", "different question"]
    assert client.system_one.await_count == 2
    assert [call.kwargs["state"]["consultation_question"] for call in client.system_one.await_args_list] == [
        "first question", "different question",
    ]
    assert all(call.kwargs["state"]["user_input"] == "captured task" for call in client.system_one.await_args_list)
    assert state.baseline == original_messages
    assert evidence == original_evidence


@pytest.mark.asyncio
async def test_scoring_question_is_redacted_and_automatic_none_keeps_old_shape():
    builder = _Builder()
    client = _scoring_client()
    config = MoAConfig(reference_models=(_reference(),), reference_context_builder=builder, mode="jev_routed", jev=JevConfig(client=client))
    state = _state()
    try:
        await prepare_reference(config, state, state.baseline, (state.active_key[0], 2), question="Check api_key=question-secret")
        first = client.system_one.await_args.kwargs["state"]
        assert "question-secret" not in first["consultation_question"]
        assert builder.snapshots[0].question == "Check api_key=question-secret"
        await prepare_reference(config, state, state.baseline, (state.active_key[0], 2))
        assert "consultation_question" not in client.system_one.await_args.kwargs["state"]
    finally:
        await client.aclose()


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize("inputs", [{"question": None}, {"question": 1}, {"question": []}, {"call_goal": "not a question"}, {"question": "ok", "extra": True}])
async def test_invalid_question_inputs_do_not_spend_reference_budget(inputs):
    state = _state()
    reference = _reference()
    tool = ConsultReferenceModels(MoAConfig(reference_models=(reference,)))
    token = active_moa.set(state)
    try:
        assert (await tool.invoke(inputs)).success is False
    finally:
        active_moa.reset(token)
    assert state.reference_calls == 0
    reference.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_explicit_question_is_not_silently_ignored_or_truncated():
    reference = _reference()
    state = _state()
    question = "specific question " * 2000
    await prepare_reference(
        MoAConfig(reference_models=(reference,)), state, state.baseline,
        (state.active_key[0], 2), delivery="tool", question="  " + question + "  ",
    )
    assert reference.invoke.await_args.kwargs["messages"][-1].content == question.strip()


@pytest.mark.asyncio
async def test_models_and_builders_cannot_mutate_sibling_or_scoring_source():
    source = [UserMessage(content="original history")]
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()
    seen = []
    views = []

    class Builder:
        cache_key = "isolated-v1"

        async def build(self, snapshot, model):
            seen.append(snapshot)
            if model.name == "first":
                snapshot.messages[0].content = "first builder mutation"
                first_entered.set()
                await second_entered.wait()
            else:
                await first_entered.wait()
                assert snapshot.messages[0].content == "original history"
                second_entered.set()
            return ReferenceContextBuildResult(snapshot.messages, {
                "input_budget": 100, "input_count_after": 10, "count_estimated": True,
                "policy": "conversation", "prompt": "never-log-this-private-context",
            })

    async def invoke(messages, tools):
        info = get_current_reference_context()
        views.append(dict(info))
        with pytest.raises(TypeError):
            info["input_budget"] = 1
        messages[0].content = "model mutation"
        return AssistantMessage(content="advice")

    models = (_reference("first"), _reference("second"))
    for model in models:
        model.invoke = invoke
    result = await prepare_reference(
        MoAConfig(reference_models=models, reference_context_builder=Builder()),
        _state(), source, (object(), 2),
    )
    assert result.success_count == 2
    assert source[0].content == "original history"
    assert seen[0].messages[0] is not seen[1].messages[0]
    assert seen[0].snapshot_id == seen[1].snapshot_id
    assert {snapshot.reference_index for snapshot in seen} == {1, 2}
    assert {view["reference_index"] for view in views} == {1, 2}
    assert all("prompt" not in view and "messages" not in view and "question" not in view for view in views)
    assert get_current_reference_context() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provided_evidence", [False, True])
async def test_live_mutation_during_builder_does_not_change_captured_scoring(monkeypatch, provided_evidence):
    entered, release = asyncio.Event(), asyncio.Event()
    source = [UserMessage(content="original history")]
    evidence = {"user_input": "captured task", "recent_messages": [{"role": "user", "content": "captured evidence"}]}
    reference = _reference()

    class Builder(_Builder):
        async def build(self, snapshot, model):
            entered.set()
            await release.wait()
            assert snapshot.messages[0].content == "original history"
            return await super().build(snapshot, model)

    captured = []

    async def score(config, state, scored_evidence, sources, *, epoch):
        captured.append(scored_evidence)
        return ScoredProposals((ProposalSource(1, "advice"),), "replace")

    monkeypatch.setattr("openjiuwen.harness.moa.consultation.score_proposals", score)
    client = _scoring_client()
    config = MoAConfig(reference_models=(reference,), reference_context_builder=Builder(), mode="jev_routed", jev=JevConfig(client=client))
    state = _state()
    state.context = SimpleNamespace(get_messages=lambda: pytest.fail("live context must not be read"))
    task = asyncio.create_task(prepare_reference(config, state, source, (state.active_key[0], 2), evidence=evidence if provided_evidence else None))
    await entered.wait()
    source[0].content = "mutated live history"
    source.append(UserMessage(content="new live user"))
    evidence["recent_messages"][0]["content"] = "mutated live evidence"
    release.set()
    try:
        assert (await task).sources
    finally:
        await client.aclose()
    assert "mutated live" not in str(captured)
    assert "new live" not in str(captured)
    assert captured[0]["user_input"] == ("captured task" if provided_evidence else "original task")


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["epoch", "replacement", "closed"])
async def test_expired_snapshot_does_not_start_model_or_publish(change, caplog):
    caplog.set_level(logging.INFO, logger="agent")
    entered, release = asyncio.Event(), asyncio.Event()
    reference = _reference()

    class Builder(_Builder):
        async def build(self, snapshot, model):
            entered.set()
            await release.wait()
            return await super().build(snapshot, model)

    state = _state()
    task = asyncio.create_task(prepare_reference(
        MoAConfig(reference_models=(reference,), reference_context_builder=Builder()),
        state, state.baseline, (state.active_key[0], 2),
    ))
    await entered.wait()
    if change == "epoch":
        state.proposals.invalidate("new input")
    elif change == "replacement":
        state.proposals = ProposalStore(user_input="another task")
    else:
        state.proposals.close("task complete")
    release.set()
    result = await task
    assert result.accepted is False
    reference.invoke.assert_not_awaited()
    assert "context_epoch_expired" in caplog.text


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, "not a result", ReferenceContextBuildResult(("not a message",)), ReferenceContextBuildResult((UserMessage(content="invalid budget"),), {"input_budget": 0}), ReferenceContextBuildResult((UserMessage(content="too large"),), {"input_budget": 1, "input_count_after": 2}), ReferenceContextBuildResult((UserMessage(content="not finite"),), {"input_budget": float("nan")}), ReferenceContextBuildResult((UserMessage(content="invalid window"),), {"context_window": -1})])
async def test_invalid_builder_output_fails_only_its_reference(bad):
    class Builder:
        cache_key = "per-model-v1"

        async def build(self, snapshot, model):
            if model.name == "bad":
                return bad
            return ReferenceContextBuildResult((UserMessage(content="good context"),))

    bad_model, good_model = _reference("bad"), _reference("good")
    state = _state()
    result = await prepare_reference(
        MoAConfig(reference_models=(bad_model, good_model), reference_context_builder=Builder()),
        state, state.baseline, (state.active_key[0], 2),
    )
    assert result.success_count == 1
    assert result.reference_failure_count == 1
    bad_model.invoke.assert_not_awaited()
    good_model.invoke.assert_awaited_once()


@pytest.mark.level1
@pytest.mark.asyncio
async def test_budget_skip_keeps_reason_and_drops_private_metadata(caplog):
    caplog.set_level(logging.INFO, logger="agent")
    class Builder:
        cache_key = "budget-v1"

        async def build(self, snapshot, model):
            raise ReferenceContextError("fixed_context_over_budget", {
                "input_budget": 10, "input_count_before": 500,
                "user_input": "never-log-this-private-task", "question": "never-log-this-private-question",
            })

    reference = _reference()
    state = _state()
    result = await prepare_reference(
        MoAConfig(reference_models=(reference,), reference_context_builder=Builder()),
        state, state.baseline, (state.active_key[0], 2), question="never-log-this-private-question",
    )
    assert result.reference_failure_count == 1
    reference.invoke.assert_not_awaited()
    assert "fixed_context_over_budget" in caplog.text
    assert "never-log-this-private" not in caplog.text


@pytest.mark.level1
@pytest.mark.asyncio
async def test_cancellation_reaches_builder_and_does_not_start_models():
    entered, cancelled = asyncio.Event(), asyncio.Event()
    reference = _reference()

    class Builder:
        cache_key = "cancellable-v1"

        async def build(self, snapshot, model):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    state = _state()
    task = asyncio.create_task(prepare_reference(
        MoAConfig(reference_models=(reference,), reference_context_builder=Builder()),
        state, state.baseline, (state.active_key[0], 2),
    ))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    reference.invoke.assert_not_awaited()
    assert get_current_reference_context() is None
