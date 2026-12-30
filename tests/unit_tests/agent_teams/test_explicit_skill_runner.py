"""Request-scoped Skill visibility through the native team Runner."""

import asyncio
import uuid

import pytest

from openjiuwen.agent_teams import paths
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.core.runner import Runner
from tests.unit_tests.fixtures.mock_llm import (
    create_reasoning_response,
    create_tool_call_response,
    mock_llm_context,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_tool", [False, True])
async def test_explicit_skill_load_does_not_leak_to_next_request(tmp_path, monkeypatch, request_tool):
    monkeypatch.chdir(tmp_path)
    paths.configure_openjiuwen_home(tmp_path / "home")
    library = tmp_path / "skills"
    library.mkdir()
    paths.configure_global_skills_dir(library)
    spec = TeamAgentSpec.model_validate({
        "team_name": f"explicit-skill-{uuid.uuid4().hex[:8]}",
        "lifecycle": "persistent",
        "spawn_mode": "inprocess",
        "leader": {"member_name": "leader", "display_name": "Leader", "desc": "Answer briefly"},
        "agents": {"leader": {"model": {
            "model_client_config": {
                "client_provider": "OpenAI", "api_base": "http://mock",
                "api_key": "mock", "verify_ssl": False,
            },
            "model_request_config": {"model": "mock-model", "temperature": 0.3},
        }, "tools": [], "max_iterations": 5, "language": "cn"}},
        "transport": {"type": "inprocess"},
        "storage": {"type": "memory"},
    })
    await Runner.start()
    observed = []
    try:
        for index in range(3):
            if index == 1:
                skill = library / "deliberative-delivery"
                skill.mkdir()
                (skill / "TEAM_EXPLICIT_ONLY").write_text("", encoding="utf-8")
                (skill / "SKILL.md").write_text(
                    "---\nname: deliberative-delivery\n"
                    "description: EXPLICIT_SKILL_DESCRIPTION\n---\n"
                    "<!-- independent-review:v1 -->\nEXPLICIT_SKILL_INSTRUCTIONS\n",
                    encoding="utf-8",
                )
            with mock_llm_context(mock_memory=False) as model:
                responses = []
                if index == 1 and request_tool:
                    responses.append(create_tool_call_response(
                        "skill_tool", '{"skill_name":"deliberative-delivery"}',
                    ))
                responses.append(create_reasoning_response(content="OK", reasoning_content=""))
                model.set_responses(responses)
                query = "/deliberative-delivery prepare a plan" if index == 1 else "Hello"

                async def consume():
                    async for chunk in Runner.run_agent_team_streaming(
                        agent_team=spec, inputs={"query": query}, session="explicit-skill-session",
                    ):
                        if getattr(chunk, "type", "") == "team_completed":
                            return

                try:
                    await asyncio.wait_for(consume(), timeout=8)
                except asyncio.TimeoutError:
                    pass
                assert model.call_history
                history = repr(model.call_history)
                observed.append("EXPLICIT_SKILL_DESCRIPTION" in history)
                if index == 1:
                    assert "EXPLICIT_SKILL_INSTRUCTIONS" in repr(model.call_history[0])
                    assert "ACCEPTANCE_PRECHECK" in repr(model.call_history[0])
                else:
                    assert "EXPLICIT_SKILL_INSTRUCTIONS" not in history
                    assert "ACCEPTANCE_PRECHECK" not in history
        assert observed == [False, True, False]
    finally:
        await Runner.stop()
        paths.reset_global_skills_dir()
        paths.reset_openjiuwen_home()
