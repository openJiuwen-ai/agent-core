"""JEV routing through public DeepAgent invocations and the typed core client."""

from __future__ import annotations

import asyncio
import json
from dataclasses import FrozenInstanceError, replace
from unittest.mock import AsyncMock

import httpx
import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import AssistantMessage
from openjiuwen.core.foundation.llm.schema.message import SystemMessage, ToolMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.system_one import (
    ChoiceAnswer,
    ChoiceQuestion,
    JevSystemOneClient,
    NoulAnswer,
    SystemOneResponse,
    SystemOneUsage,
)
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.session.agent import Session
from openjiuwen.core.sys_operation import SysOperation, SysOperationCard
from openjiuwen.harness.moa import JevConfig, MoAConfig, VerifierConfig
from openjiuwen.harness.moa.state import MoAState, get_moa_snapshot
from openjiuwen.harness.moa.verifier.jev_verifier.verifier import _decode_decision, build_jev_state, decide_reference
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.schema.build_context import BuildContext
from openjiuwen.harness.schema.task import TodoItem, TodoStatus
from openjiuwen.harness.tools.todo import TodoWriteTool
from tests.unit_tests.harness.moa.helpers import Echo, _spec, agent, model, primary


def _response(consult: bool = False, **answer_overrides) -> SystemOneResponse:
    chosen = "CONSULT" if consult else "CONTINUE"
    probabilities = {"CONSULT": 0.9 if consult else 0.1, "CONTINUE": 0.1 if consult else 0.9}
    answer = ChoiceAnswer(choice=chosen, confidence=0.9, probabilities=probabilities)
    return SystemOneResponse(
        model="jev-test",
        answers={"consult_reference": answer.model_copy(update=answer_overrides)},
        usage=SystemOneUsage(input_tokens=2, output_tokens=1),
    )


def _client(*responses) -> JevSystemOneClient:
    client = JevSystemOneClient(api_key="test-key", http_client=AsyncMock(spec=httpx.AsyncClient), max_retries=0)
    client.system_one = AsyncMock(side_effect=responses or None, return_value=_response())
    client.aclose = AsyncMock()
    return client


def _config(client: JevSystemOneClient, reference=None, **routing) -> MoAConfig:
    return MoAConfig(
        mode="jev_routed",
        reference_models=(reference or model(),),
        jev=JevConfig(client=client, **routing),
    )


def _step(index: int, *tool_names: str) -> AssistantMessage:
    return AssistantMessage(
        content=f"step {index}",
        tool_calls=[
            ToolCall(id=f"call-{index}-{offset}", type="function", name=name, arguments='{"value": "result"}')
            for offset, name in enumerate(tool_names or ("echo",))
        ],
    )


def test_jev_config_defaults_are_frozen_keyword_only_and_keep_client_identity():
    client = _client()
    config = JevConfig(client=client)
    assert (config.interval, config.recent_messages, config.timeout) == (10, 5, 30.0)
    assert config.max_jev_calls is config.max_reference_calls is None
    assert config.client is client
    with pytest.raises(FrozenInstanceError):
        config.interval = 1
    with pytest.raises(TypeError):
        JevConfig(client)
    assert replace(config, interval=1).client is client


@pytest.mark.parametrize("field", ["interval", "recent_messages"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "3", None])
def test_jev_config_rejects_nonpositive_or_noninteger_cadence(field, value):
    with pytest.raises(BaseError) as error:
        JevConfig(client=_client(), **{field: value})
    assert error.value.status is StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR


@pytest.mark.parametrize("value", [0, -0.1, float("nan"), float("inf"), True, "3", None])
def test_jev_config_requires_finite_positive_timeout(value):
    with pytest.raises(BaseError) as error:
        JevConfig(client=_client(), timeout=value)
    assert error.value.status is StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR


@pytest.mark.parametrize("field", ["max_jev_calls", "max_reference_calls"])
@pytest.mark.parametrize("value", [-1, True, 0.5, "3"])
def test_jev_config_rejects_invalid_budgets(field, value):
    with pytest.raises(BaseError) as error:
        JevConfig(client=_client(), **{field: value})
    assert error.value.status is StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR


@pytest.mark.parametrize("client", [None, object()])
def test_jev_config_requires_a_constructed_core_client(client):
    with pytest.raises(BaseError) as error:
        JevConfig(client=client)
    assert error.value.status is StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"jev": object()},
        {"scorer": AsyncMock(return_value=0.5)},
        {"verifier": VerifierConfig(interval=1)},
        {"verifier": VerifierConfig(max_verifier_calls=0)},
        {"verifier": VerifierConfig(max_reference_calls=0)},
    ],
)
def test_jev_mode_requires_jev_and_rejects_verifier_settings(arguments):
    options = {"jev": JevConfig(client=_client()), **arguments}
    if not arguments:
        options = {}
    with pytest.raises(BaseError):
        MoAConfig(mode="jev_routed", reference_models=(model(),), **options)


@pytest.mark.parametrize("mode", ["aggregator_on_demand", "verifier_routed"])
def test_other_modes_reject_jev_configuration(mode):
    with pytest.raises(BaseError):
        MoAConfig(
            mode=mode,
            reference_models=(model(),),
            scorer=lambda *_: 0.5,
            jev=JevConfig(client=_client()),
        )


def test_explicit_default_verifier_is_compatible_with_jev_mode():
    client = _client()
    config = MoAConfig(
        mode="jev_routed", reference_models=(model(),), jev=JevConfig(client=client), verifier=VerifierConfig()
    )
    assert config.jev.client is client


def test_jev_spec_build_keeps_runtime_client_identity_and_serialized_spec_unchanged():
    client = _client()
    config = _config(client)
    spec = _spec()
    serialized = spec.model_dump_json()
    context = BuildContext(moa=config)
    deep = spec.build(context)
    assert deep.deep_config.moa is config
    assert deep.deep_config.moa.jev.client is client
    assert context.moa is config
    assert spec.model_dump_json() == serialized
    assert "moa" not in serialized



def _quality(value):
    from openjiuwen.core.foundation.llm.system_one import ScoreAnswer
    return ScoreAnswer(
        score=2 * value, confidence=0.01, legend={"0": "low", "1": "medium", "2": "high"},
        probabilities={"0": 1 - value, "1": 0.0, "2": value},
    )


def _scores(values):
    return SystemOneResponse(
        model="jev-test",
        answers={key: _quality(value) if isinstance(value, (int, float)) else value for key, value in values.items()},
        usage=SystemOneUsage(input_tokens=2, output_tokens=1),
    )


def _scoring_client(execution=0.35, proposals=None):
    client = _client()

    async def answer(*, state, questions, **kwargs):
        del state, kwargs
        return _scores({
            key: execution if key == "execution_quality" else (proposals or {}).get(key, 0.9)
            for key in questions
        })

    client.system_one = AsyncMock(side_effect=answer)
    return client


def _reference(text="proposal"):
    reference = model()
    reference.invoke = AsyncMock(return_value=AssistantMessage(content=text))
    return reference


@pytest.mark.parametrize("field", ["execution_score_threshold", "proposal_score_threshold"])
@pytest.mark.parametrize("value", [True, False, -0.1, 1.1, float("nan"), float("inf"), "0.5", None, 10**400])
def test_thresholds_reject_invalid_numbers(field, value):
    with pytest.raises(BaseError):
        JevConfig(client=_client(), **{field: value})


@pytest.mark.parametrize("value", [0, 1, 0.5, 0.7])
def test_thresholds_accept_endpoints(value):
    config = JevConfig(client=_client(), execution_score_threshold=value, proposal_score_threshold=value)
    assert config.execution_score_threshold == config.proposal_score_threshold == value


@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_history_configuration_requires_boolean(value):
    with pytest.raises(BaseError):
        MoAConfig(reference_models=(model(),), persist_reference_proposals=value)


@pytest.mark.parametrize("quality,consult", [(0.49, True), (0.50, False), (0.51, False)])
def test_execution_boundary_does_not_apply_confidence_gate(quality, consult):
    assert _decode_decision(_scores({"execution_quality": quality})) is consult


@pytest.mark.parametrize("changes", [
    {"score": True}, {"score": "1.4"}, {"score": float("nan")}, {"score": 3},
    {"confidence": False}, {"confidence": float("inf")}, {"confidence": -0.1},
    {"probabilities": {"0": 0.5, "1": 0.5}},
    {"probabilities": {"0": 0.7, "1": 0.7, "2": 0.7}},
    {"probabilities": {"0": True, "1": 0.0, "2": 0.0}},
    {"probabilities": {"0": 10**400, "1": 0, "2": 0}},
    {"legend": {"0": "low"}}, {"score": 0.0},
])
def test_invalid_quality_is_rejected(changes):
    from openjiuwen.harness.moa.verifier.jev_verifier.scoring import decode_quality
    with pytest.raises(ValueError):
        decode_quality(_quality(0.7).model_copy(update=changes))


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("persist", [False, True])
async def test_wire_shared_evidence_and_sorted_delivery(active, persist):
    from openjiuwen.harness.moa.evidence import REFERENCE_METADATA
    from tests.unit_tests.harness.moa.helpers import consult_call
    requests = []

    async def handle(request):
        wire = json.loads(request.content)
        requests.append(wire)
        values = {"execution_quality": 0.35, "reference-1": 0.7, "reference-2": 0.35, "reference-3": 0.9}
        return httpx.Response(200, json=_scores({key: values[key] for key in wire["questions"]}).model_dump())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = JevSystemOneClient(api_key="test", http_client=http, max_retries=0, model_name="jev-test")
        references = tuple(_reference(text) for text in ["check retries", "generic advice", "check <keys>&"])
        primary_model = primary(_step(1), _step(2), consult_call() if active else _step(3), AssistantMessage(content="done"))
        config = MoAConfig(
            reference_models=references, mode="jev_routed", jev=JevConfig(client=client, interval=3),
            persist_reference_proposals=persist,
        )
        deep = agent(primary_model, config, tools=[Echo()])
        session = Session(card=deep.card)
        await deep.invoke("repair duplicate requests", session=session)
        assert len(requests) == (1 if active else 2)
        proposal_request = requests[-1]
        assert set(proposal_request["state"]) == {"user_input", "recent_messages", "proposals"}
        assert set(proposal_request["questions"]) == {"reference-1", "reference-2", "reference-3"}
        assert all(question["type"] == "score" and len(question["criteria"]) == 3
                   for question in proposal_request["questions"].values())
        if not active:
            assert requests[0]["state"] == {
                key: proposal_request["state"][key] for key in ("user_input", "recent_messages")
            }
            assert len(requests[0]["state"]["recent_messages"]) == 5
            assert requests[0]["state"]["recent_messages"][-1]["tool_call_id"] == "call-3-0"
        assert "todos" not in str(requests)
        sent = primary_model.invoke.await_args.kwargs["messages"]
        deliveries = [message for message in sent if "<reference_proposals>" in str(message.content)]
        assert len(deliveries) == 1
        delivery = deliveries[0]
        assert delivery.role == ("tool" if active and persist else "user")
        assert delivery.content.index('id="reference-3"') < delivery.content.index('id="reference-1"')
        assert "generic advice" not in delivery.content and "0.7" not in delivery.content
        assert "&lt;keys&gt;&amp;" in delivery.content
        if active and persist:
            assert delivery.tool_call_id == "consult-1"
        assert bool(delivery.metadata.get("transient")) is not persist
        history = deep.react_agent.context_engine.get_context(session_id=session.get_session_id()).get_messages()
        recorded = [message for message in history if message.metadata.get(REFERENCE_METADATA)]
        assert len(recorded) == (1 if persist else 0)
        for reference in references:
            reference.invoke.assert_awaited_once()
            assert reference.invoke.await_args.kwargs["tools"] is None


@pytest.mark.asyncio
async def test_default_ten_round_cadence_and_active_deduplication():
    from tests.unit_tests.harness.moa.helpers import consult_call
    client = _scoring_client(execution=0.9)
    reference = _reference()
    responses = [_step(i) if i != 10 else consult_call() for i in range(1, 21)]
    primary_model = primary(*responses, AssistantMessage(content="done"))
    deep = agent(primary_model, _config(client, reference), tools=[Echo()])
    await deep.invoke("task", session=Session(card=deep.card))
    assert [set(call.kwargs["questions"]) for call in client.system_one.await_args_list] == [
        {"reference-1"}, {"execution_quality"},
    ]
    last_execution = client.system_one.await_args.kwargs["state"]["recent_messages"][-1]
    assert last_execution["tool_call_id"] == "call-20-0"
    reference.invoke.assert_awaited_once()
    assert all("<reference_proposals>" not in str(call.kwargs["messages"]) for call in primary_model.invoke.await_args_list[:10])


@pytest.mark.asyncio
async def test_no_initial_call_and_normal_unfinished_progress_rubric():
    from openjiuwen.harness.prompts.moa_jev import build_jev_question
    client = _scoring_client()
    reference = _reference()
    deep = agent(primary(AssistantMessage(content="done")), _config(client, reference))
    await deep.invoke("simple task", session=Session(card=deep.card))
    client.system_one.assert_not_awaited()
    reference.invoke.assert_not_awaited()
    question = build_jev_question()
    assert "not a completion percentage" in question.instructions
    assert "unfinished task is not by itself low quality" in question.instructions
    assert "first time" in question.instructions


def test_execution_question_keeps_three_ordered_score_levels():
    from openjiuwen.harness.prompts.moa_jev import build_jev_question

    question = build_jev_question()
    wire = question.model_dump(exclude_none=True)
    assert set(wire) == {"type", "instructions", "criteria"}
    assert wire["type"] == "score" and len(wire["criteria"]) == 3
    assert all(isinstance(criterion, str) and criterion.strip() for criterion in question.criteria)
    assert [criterion.split(":", 1)[0] for criterion in question.criteria] == ["Low", "Medium", "High"]


@pytest.mark.asyncio
@pytest.mark.parametrize("messages", [[], [AssistantMessage(content="Investigating")]])
async def test_sparse_execution_evidence_still_uses_the_three_level_question(messages):
    client = _scoring_client(execution=0.5)
    state = MoAState(problem="repair duplicate requests")
    decision = await decide_reference(JevConfig(client=client), state, messages)
    assert decision is False
    client.system_one.assert_awaited_once()
    call = client.system_one.await_args.kwargs
    assert set(call["questions"]) == {"execution_quality"}
    assert len(call["state"]["recent_messages"]) == len(messages)
    assert call["state"]["user_input"] == state.problem
    assert len(call["questions"]["execution_quality"].criteria) == 3


@pytest.mark.asyncio
async def test_active_is_early_but_requires_one_round_and_a_sole_tool_call():
    from tests.unit_tests.harness.moa.helpers import consult_call
    client = _scoring_client()
    reference = _reference()
    mixed = AssistantMessage(content="", tool_calls=[
        ToolCall(id="mixed-echo", type="function", name="echo", arguments="{}"),
        ToolCall(id="mixed-consult", type="function", name="consult_reference_models", arguments="{}"),
    ])
    primary_model = primary(consult_call("too-early"), mixed, consult_call("valid"), AssistantMessage(content="done"))
    deep = agent(primary_model, _config(client, reference), tools=[Echo()])
    await deep.invoke("task", session=Session(card=deep.card))
    reference.invoke.assert_awaited_once()
    client.system_one.assert_awaited_once()
    assert set(client.system_one.await_args.kwargs["questions"]) == {"reference-1"}
    text = str(primary_model.invoke.await_args.kwargs["messages"])
    assert "Complete one primary-model turn" in text and "must be called alone" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [False, True])
async def test_low_scores_clear_only_transient_advice_and_history_appends(persist):
    from openjiuwen.harness.moa.evidence import REFERENCE_METADATA
    client = _scoring_client()
    batch = 0

    async def score(*, state, questions, **kwargs):
        nonlocal batch
        del state, kwargs
        if "execution_quality" in questions:
            return _scores({"execution_quality": 0.35})
        batch += 1
        return _scores({"reference-1": 0.9 if batch < 3 else 0.2})

    client.system_one.side_effect = score
    reference = _reference()
    reference.invoke.side_effect = [AssistantMessage(content=text) for text in ("advice-A", "advice-B", "advice-C")]
    primary_model = primary(_step(1), _step(2), _step(3), AssistantMessage(content="done"))
    deep = agent(primary_model, MoAConfig(
        reference_models=(reference,), mode="jev_routed", jev=JevConfig(client=client, interval=1),
        persist_reference_proposals=persist,
    ), tools=[Echo()])
    session = Session(card=deep.card)
    await deep.invoke("task", session=session)
    final = str(primary_model.invoke.await_args.kwargs["messages"])
    assert ("advice-A" in final) is persist
    assert ("advice-B" in final) is persist
    assert "advice-C" not in final
    history = deep.react_agent.context_engine.get_context(session_id=session.get_session_id()).get_messages()
    assert len([m for m in history if m.metadata.get(REFERENCE_METADATA)]) == (2 if persist else 0)
    for call in client.system_one.await_args_list:
        assert "advice-A" not in str(call.kwargs["state"]["recent_messages"])
        assert "advice-B" not in str(call.kwargs["state"]["recent_messages"])


def test_evidence_is_detached_redacted_and_excludes_initial_input_and_old_advice():
    from openjiuwen.harness.moa.evidence import MESSAGE_ID, reference_metadata
    messages = [
        UserMessage(content="task token=secret", metadata={MESSAGE_ID: "initial"}),
        SystemMessage(content="system-private"),
        UserMessage(content="old-private", metadata=reference_metadata("batch-1")),
        UserMessage(content="temporary-private", metadata={"transient": True}),
        AssistantMessage(content="visible", tool_calls=[
            ToolCall(id="tool-1", type="function", name="echo", arguments='{"token":"secret","value":"ok"}'),
        ]),
        ToolMessage(content="password=secret", tool_call_id="tool-1"),
        UserMessage(content=[{"type": "text", "text": "follow-up"}, {"type": "image_url", "image_url": "private-image"}]),
        UserMessage(content=[{"type": "image_url", "image_url": "media-only"}]),
    ]
    before = [message.model_dump() for message in messages]
    state = build_jev_state(messages, 5, "task token=secret", input_message_id="initial")
    assert len(state["recent_messages"]) == 3
    assert state["recent_messages"][1]["tool_call_id"] == "tool-1"
    assert state["recent_messages"][1]["name"] == "echo"
    assert all(term not in str(state) for term in ("secret", "old-private", "temporary-private", "system-private", "private-image", "media-only"))
    assert before == [message.model_dump() for message in messages]
    messages[4].tool_calls[0].arguments = "changed"
    assert "changed" not in str(state)


@pytest.mark.asyncio
async def test_original_input_survives_raw_query_enrichment_and_old_session_history():
    client = _scoring_client(execution=0.9)
    primary_model = primary(_step(1), AssistantMessage(content="first"), _step(2), AssistantMessage(content="second"))
    deep = agent(primary_model, _config(client, interval=1), tools=[Echo()])
    session = Session(card=deep.card)
    await deep.invoke({"query": "enriched first", "raw_query": "first original"}, session=session)
    await deep.invoke({"query": "enriched second", "raw_query": "second original"}, session=session)
    first, second = [call.kwargs["state"] for call in client.system_one.await_args_list]
    assert first["user_input"] == "first original"
    assert second["user_input"] == "second original"
    assert all(message["role"] != "user" for message in first["recent_messages"])
    assert "first" not in str(second["recent_messages"])


@pytest.mark.asyncio
async def test_timeout_and_invalid_execution_continue_without_verifier_fallback(monkeypatch):
    scorer = AsyncMock(side_effect=AssertionError("no fallback"))
    monkeypatch.setattr("openjiuwen.harness.rails.moa_rail.score_progress", scorer)
    client = _scoring_client()
    client.system_one.side_effect = [TimeoutError(), None, ValueError("offline")]
    reference = _reference()
    deep = agent(primary(_step(1), _step(2), _step(3), AssistantMessage(content="done")),
                 _config(client, reference, interval=1), tools=[Echo()])
    await deep.invoke("task", session=Session(card=deep.card))
    assert client.system_one.await_count == 3
    reference.invoke.assert_not_awaited()
    scorer.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_native_todo_reads(monkeypatch):
    reader = AsyncMock(side_effect=AssertionError("must not read Todo"))
    monkeypatch.setattr(TodoWriteTool, "load_todos", reader)
    client = _scoring_client(execution=0.9)
    deep = agent(primary(_step(1), AssistantMessage(content="done")), _config(client, interval=1), tools=[Echo()])
    await deep.invoke("task", session=Session(card=deep.card))
    reader.assert_not_awaited()
    assert set(client.system_one.await_args.kwargs["state"]) == {"user_input", "recent_messages"}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["execution", "proposal"])
async def test_cancellation_propagates_and_does_not_publish(phase):
    client = _scoring_client()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def wait(*, state, questions, **kwargs):
        del state, kwargs
        if phase == "proposal" and "execution_quality" in questions:
            return _scores({"execution_quality": 0.35})
        started.set()
        try:
            await asyncio.sleep(3600)
        finally:
            cancelled.set()

    client.system_one.side_effect = wait
    primary_model = primary(_step(1), AssistantMessage(content="done"))
    deep = agent(primary_model, _config(client, _reference(), interval=1), tools=[Echo()])
    task = asyncio.create_task(deep.invoke("task", session=Session(card=deep.card)))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    assert primary_model.invoke.await_count == 1


@pytest.mark.asyncio
async def test_active_failure_consumes_shared_budget_and_skips_same_round():
    from tests.unit_tests.harness.moa.helpers import consult_call
    client = _scoring_client()
    reference = _reference()
    reference.invoke.side_effect = RuntimeError("offline")
    deep = agent(primary(_step(1), consult_call(), _step(3), consult_call("second"), AssistantMessage(content="done")),
                 _config(client, reference, interval=2, max_reference_calls=1), tools=[Echo()])
    await deep.invoke("task", session=Session(card=deep.card))
    reference.invoke.assert_awaited_once()
    client.system_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_exhausted_execution_budget_does_not_block_active_consultation():
    from tests.unit_tests.harness.moa.helpers import consult_call
    client = _scoring_client()
    reference = _reference()
    deep = agent(primary(_step(1), consult_call(), AssistantMessage(content="done")),
                 _config(client, reference, interval=1, max_jev_calls=0), tools=[Echo()])
    await deep.invoke("task", session=Session(card=deep.card))
    reference.invoke.assert_awaited_once()
    assert set(client.system_one.await_args.kwargs["questions"]) == {"reference-1"}


@pytest.mark.asyncio
async def test_history_model_retry_does_not_append_or_score_twice():
    from openjiuwen.harness.moa.evidence import REFERENCE_METADATA

    class Retry(DeepAgentRail):
        async def on_model_exception(self, ctx):
            if ctx.retry_attempt == 0:
                ctx.request_retry()

    client = _scoring_client()
    reference = _reference()
    primary_model = primary(_step(1), RuntimeError("retry"), AssistantMessage(content="done"), AssistantMessage(content="new"))
    deep = agent(primary_model, _config(client, reference, interval=1), tools=[Echo()], rails=[Retry()])
    session = Session(card=deep.card)
    await deep.invoke("first task", session=session)
    await deep.invoke("second task", session=session)
    reference.invoke.assert_awaited_once()
    assert client.system_one.await_count == 2
    for call in primary_model.invoke.await_args_list[1:]:
        assert len([m for m in call.kwargs["messages"] if m.metadata.get(REFERENCE_METADATA)]) == 1
