# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from types import SimpleNamespace

import pytest

from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.core.single_agent.prompts.builder import SystemPromptBuilder
from openjiuwen.harness.rails import (
    EvolutionInterruptRail,
    SkillEvolutionRail,
    TeamMemberSkillEvolutionRail,
    TeamSkillEvolutionRail,
)
from openjiuwen.harness.rails.evolution import EvolutionReviewRuntime


@pytest.mark.asyncio
async def test_member_and_single_agent_evolution_capabilities(tmp_path):
    processor = TrajectorySpanProcessor()
    rail = TeamMemberSkillEvolutionRail(
        str(tmp_path), llm=object(), model="mock-model", signal_trigger=True,
        review_runtime=EvolutionReviewRuntime(), trajectory_span_processor=processor,
    )

    def make_agent():
        tools = {}
        return SimpleNamespace(
            card=SimpleNamespace(id="test-member"),
            system_prompt_builder=SystemPromptBuilder(),
            ability_manager=SimpleNamespace(
                add_ability=lambda card, tool: tools.update({card.name: tool}),
                remove_ability=tools.pop,
            ),
            deep_config=SimpleNamespace(subagents=[]),
        ), tools

    agent, tools = make_agent()
    rail.init(agent)
    try:
        assert set(tools) == {"list_skill_experiences", "read_skill_experiences"}
        assert agent.deep_config.subagents == []
        assert rail.signal_trigger
        await rail.before_model_call(SimpleNamespace(agent=agent))
        for language in ("cn", "en"):
            prompt = agent.system_prompt_builder.get_section("evolution_protocol").render(language)
            assert "send_message" in prompt
            assert "Leader" in prompt
    finally:
        rail.uninit(agent)
    assert not tools

    single = SkillEvolutionRail(
        str(tmp_path), llm=object(), model="mock-model",
        review_runtime=EvolutionReviewRuntime(), trajectory_span_processor=processor,
    )
    agent, tools = make_agent()
    single.init(agent)
    try:
        assert {"prepare_skill_evolution", "evolve_review_task", "evolve_skill_experiences",
                "simplify_skill_experiences"} <= set(tools)
        assert len(agent.deep_config.subagents) == 1
    finally:
        single.uninit(agent)


@pytest.mark.level1
def test_unnamed_member_falls_back_to_own_trace(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import set_span_in_context

    from openjiuwen.extensions.observability.semconv import AT_TEAM_NAME, GEN_AI_OPERATION_NAME
    from openjiuwen.extensions.observability.span_context import bind_root_span_context

    processor = TrajectorySpanProcessor()
    rail = TeamMemberSkillEvolutionRail(
        str(tmp_path), llm=object(), model="mock-model", trajectory_span_processor=processor,
        review_runtime=EvolutionReviewRuntime(),
    )
    provider = TracerProvider()
    provider.add_span_processor(processor)
    tracer = provider.get_tracer(__name__)
    team = tracer.start_span("team.test", attributes={AT_TEAM_NAME: "test"})
    own = tracer.start_span("agent.unnamed")
    ctx = SimpleNamespace(agent=SimpleNamespace(card=SimpleNamespace(id="member-id")))
    try:
        with bind_root_span_context(team, session_id="session"):
            handle = rail._subscribe_trajectory(ctx, session_id="session", trace_id=f"{own.context.trace_id:032x}")
        try:
            for root in (team, own):
                tracer.start_span(
                    "chat model", context=set_span_in_context(root), attributes={GEN_AI_OPERATION_NAME: "chat"},
                ).end()
                trajectory, issues = processor.drain(handle)
                assert not issues
                if root is team:
                    assert trajectory is None
                else:
                    assert trajectory is not None
        finally:
            processor.unsubscribe(handle)
    finally:
        team.end()
        own.end()
        provider.shutdown()


@pytest.mark.asyncio
async def test_member_evolution_captures_scheduled_harness_round(tmp_path, monkeypatch):
    import asyncio
    from contextlib import AsyncExitStack

    from openai.resources.chat.completions import AsyncCompletions
    from openai.types.chat import ChatCompletion, ChatCompletionChunk

    from openjiuwen.agent_evolving.trajectory.spans import iter_payload_spans, span_attributes
    from openjiuwen.agent_teams.harness.native_harness import NativeHarness
    from openjiuwen.agent_teams.observability.rail import TeamObservabilityRail
    from openjiuwen.agent_teams.observability.setup import acquire_observability, release_observability
    from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.session.agent import Session
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard
    from openjiuwen.extensions.observability.config import ObservabilityConfig
    from openjiuwen.extensions.observability.demand import get_trajectory_span_processor
    from openjiuwen.extensions.observability.semconv import AT_TEAM_NAME, GEN_AI_AGENT_NAME
    from openjiuwen.extensions.observability.setup import get_tracer
    from openjiuwen.extensions.observability.span_context import clear_root_span, set_root_span
    from openjiuwen.harness.observability.rail import AgentObservabilityRail
    from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec, TeamModelConfig

    model_config = TeamModelConfig(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI", api_key="mock", api_base="http://mock.invalid",
        ),
        model_request_config=ModelRequestConfig(model="mock-model"),
    )

    both_in_model = asyncio.Event()
    member_queries = set()

    async def complete(self, **kwargs):
        for message in kwargs.get("messages", ()):
            content = message.get("content")
            if isinstance(content, str) and content.startswith("Complete an ordinary task for member-"):
                member_queries.add(content)
                if len(member_queries) == 2:
                    both_in_model.set()
                await asyncio.wait_for(both_in_model.wait(), 8)
                break
        response = {"id": "mock", "created": 0, "model": "mock-model"}
        message = {"role": "assistant", "content": "ordinary task complete"}
        if kwargs.get("stream"):
            async def chunks():
                yield ChatCompletionChunk(**response, object="chat.completion.chunk", choices=[
                    {"index": 0, "delta": message, "finish_reason": "stop"},
                ])
            return chunks()
        return ChatCompletion(**response, object="chat.completion", choices=[
            {"index": 0, "message": message, "finish_reason": "stop"},
        ])

    monkeypatch.setattr(AsyncCompletions, "create", complete)
    session_id = "trajectory-team-session"
    team_id = "trajectory-team"
    processor = get_trajectory_span_processor()
    async def run_member(name):
        rail = TeamMemberSkillEvolutionRail(
            str(tmp_path / "skills"), llm=model_config.build(), model="mock-model",
            review_runtime=EvolutionReviewRuntime(), trajectory_span_processor=processor,
            review_trigger=False,
        )
        card = AgentCard(id=name, name=name)
        harness = NativeHarness(
            DeepAgentSpec(card=card, model=model_config, enable_sys_operation=False),
            extra_rails=[TeamObservabilityRail(), AgentObservabilityRail(), rail],
            is_team_agent=True,
        )
        harness_cleanup.push_async_callback(harness.stop)
        session = Session(session_id=session_id, card=card)
        finished = asyncio.get_running_loop().create_future()

        async def on_round(kind, result):
            if kind == "finished" and not finished.done():
                finished.set_result(result)

        await harness.subscribe(on_round=on_round)
        await session.pre_run()
        session_cleanup.push_async_callback(session.post_run)
        await harness.start(session=session)
        await harness.send(f"Complete an ordinary task for {name}")
        result = await asyncio.wait_for(finished, 12)
        assert result["output"] == "ordinary task complete"
        return name, rail

    async with AsyncExitStack() as cleanup:
        config = ObservabilityConfig(enabled=True, exporter="file", traces_dir=str(tmp_path))
        acquire_observability(config, export=False)
        cleanup.callback(release_observability)
        root = get_tracer("case147-test").start_span(f"team.{team_id}", attributes={AT_TEAM_NAME: team_id})
        cleanup.callback(root.end)
        set_root_span(root, session_id=session_id)
        cleanup.callback(clear_root_span, session_id=session_id)
        await Runner.start()
        cleanup.push_async_callback(Runner.stop)
        session_cleanup = await cleanup.enter_async_context(AsyncExitStack())
        harness_cleanup = await cleanup.enter_async_context(AsyncExitStack())
        members = await asyncio.gather(run_member("member-a"), run_member("member-b"))
        for name, rail in members:
            trajectory = rail.get_trajectory(session_id=session_id, member_id=name)
            assert trajectory is not None, name
            spans = list(iter_payload_spans(trajectory.copy_compact_payload()))
            for prefix in ("chat ", "context.window.commit"):
                agents = {
                    span_attributes(span).get(GEN_AI_AGENT_NAME)
                    for span in spans if span["name"].startswith(prefix)
                }
                assert agents == {name}, prefix



@pytest.mark.asyncio
@pytest.mark.parametrize("kind,name", [("skill", "pptx"), ("swarm-skill", "team-presentation")])
@pytest.mark.parametrize("decision", ["allow_once", "reject", "auto_save"])
async def test_leader_prepare_and_reviewed_submission_storage(tmp_path, monkeypatch, kind, name, decision):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import set_span_in_context

    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        InvokeInputs,
        ModelCallInputs,
        ToolCallInputs,
    )
    from openjiuwen.extensions.observability.semconv import AT_TEAM_NAME, GEN_AI_OPERATION_NAME
    from openjiuwen.extensions.observability.span_context import bind_root_span_context
    from openjiuwen.harness.rails.interrupt.interrupt_base import ApproveResult, InterruptResult, RejectResult
    from openjiuwen.harness.tools.subagent.task_tool import TaskTool

    team_id = "test-team"
    session_id = "leader-review-session"
    skill = tmp_path / name
    skill.mkdir()
    definition = skill / "SKILL.md"
    original = f"---\nname: {name}\nkind: {kind}\ndescription: Test Skill\n---\n# Instructions\n"
    definition.write_text(original)
    processor = TrajectorySpanProcessor()
    async def run_reviewer(self, inputs, **kwargs):
        assert inputs["subagent_type"] == "evolution_reviewer"
        assert ref in inputs["task_description"]
        reviewer, = agent.deep_config.subagents
        submit = next(tool for tool in reviewer.tools if tool.card.name == "submit_evolution_review")
        return await submit.invoke({
            "evolution_review_ref": ref, "subject": subject, "outcome": "recommend_evolve",
            "evidence_refs": [],
            "proposals": [{
                "proposal_id": "precheck", "reason": "Avoid failing after starting work",
                "experience": {"target": "description", "summary": "Check inputs",
                               "content": "Validate inputs before starting."},
            }],
        }, **kwargs)

    monkeypatch.setattr(TaskTool, "invoke", run_reviewer)
    runtime = EvolutionReviewRuntime()
    rail = TeamSkillEvolutionRail(
        str(tmp_path), llm=object(), model="mock-model", team_id=team_id,
        trajectory_span_processor=processor, review_runtime=runtime,
    )
    approval = EvolutionInterruptRail(
        auto_save=decision == "auto_save", review_runtime=runtime,
        submission_service=rail.approval_submission_service,
    )
    tools = {}
    agent = SimpleNamespace(
        card=SimpleNamespace(id="test-leader"), deep_config=SimpleNamespace(subagents=[]),
        system_prompt_builder=SystemPromptBuilder(),
        ability_manager=SimpleNamespace(
            add_ability=lambda card, tool: tools.update({card.name: tool}), remove_ability=tools.pop,
        ),
    )
    session = SimpleNamespace(get_session_id=lambda: session_id)
    rail.init(agent)
    provider = TracerProvider()
    provider.add_span_processor(processor)
    tracer = provider.get_tracer("case147-test")
    root = tracer.start_span(f"team.{team_id}", attributes={AT_TEAM_NAME: team_id})
    invoke_ctx = AgentCallbackContext(agent=agent, session=session, inputs=InvokeInputs(
        query="Add a reusable precheck", conversation_id=session_id,
    ))
    try:
        await rail.before_model_call(SimpleNamespace(agent=agent))
        section = agent.system_prompt_builder.get_section("evolution_team_protocol")
        for language in ("cn", "en"):
            prompt = section.render(language)
            positions = [
                prompt.index(name)
                for name in ("prepare_skill_evolution", "evolve_review_task", "evolve_skill_experiences")
            ]
            assert positions == sorted(positions)
            assert "swarm-skill" in prompt
        assert any(item.agent_card.name == "evolution_reviewer" for item in agent.deep_config.subagents)
        with bind_root_span_context(root, session_id=session_id):
            await rail.before_invoke(invoke_ctx)
            try:
                with tracer.start_as_current_span("llm.call", context=set_span_in_context(root),
                                                  attributes={GEN_AI_OPERATION_NAME: "chat"}):
                    pass
                await rail.after_model_call(AgentCallbackContext(
                    agent=agent, session=session, inputs=ModelCallInputs(response=None),
                ))
                assert rail.get_trajectory(session_id=session_id, team_id=team_id) is not None
                subject = {"kind": kind, "name": name}
                prepared = await tools["prepare_skill_evolution"].invoke(
                    {"subject": subject, "user_confirmed": True, "user_intent": "Add a reusable precheck"},
                    session=session,
                )
                assert prepared.success, prepared.error
                assert prepared.data["subject"] == subject
                ref = prepared.data["evolution_review_ref"]
                review = await tools["evolve_review_task"].invoke(
                    {"subject": subject, "evolution_review_ref": ref}, session=session,
                )
                assert review.success, review.error
                assert review.data["review_result"]["status"] == "review_completed"
                args = review.data["proposal_selection_for_submission"]
                submit_ctx = AgentCallbackContext(agent=agent, session=session, inputs=ToolCallInputs(
                    tool_name="evolve_skill_experiences", tool_args=args,
                ))
                first = await approval.resolve_interrupt(submit_ctx, None, None)
                assert list(skill.iterdir()) == [definition]
                if decision != "auto_save":
                    assert isinstance(first, InterruptResult)
                    final = await approval.resolve_interrupt(submit_ctx, None, {"action": decision})
                else:
                    final = first
                if decision == "reject":
                    assert isinstance(final, RejectResult)
                    assert list(skill.iterdir()) == [definition]
                else:
                    assert isinstance(final, ApproveResult)
                    saved = await tools["evolve_skill_experiences"].invoke(args, session=session)
                    assert saved.success, saved.error
                    assert saved.data["applied_count"] == 1
                    log = await rail.store.load_full_evolution_log(name, subject_kind=kind)
                    assert [record.summary for record in log.entries] == ["Check inputs"]
                    assert (skill / "evolutions.json").is_file()
                    assert definition.read_text().startswith(original)
                    assert "Check inputs" in definition.read_text()
                if decision == "reject":
                    assert definition.read_text() == original
            finally:
                await rail.after_invoke(invoke_ctx)
    finally:
        rail.uninit(agent)
        root.end()
        provider.shutdown()
