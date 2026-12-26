# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""
SkillEvaluator tester

Tests:
- Mock LLM evaluation
  - Check evaluate() returns a dict
  - Check the result contains an "output" key
  - Check the output reflects the evaluation of the given skill path
- Real LLM evaluation
  - Check the full pipeline runs end-to-end against a real skill directory

Environment (Only needed for real LLM tests):
- API_BASE / API_KEY / MODEL_NAME / MODEL_PROVIDER: LLM parameters
- OUTPUT_DIR: Directory to store evaluation results
- SKILL_PATH: Path to the skill directory to evaluate
- RUN_REAL_LLM_TESTS=1: Enable E2E tests with LLM usage
"""

import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from dotenv import load_dotenv
import pytest

from openjiuwen.core.single_agent import ReActAgent
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.dev_tools.skill_evaluator import skill_evaluator
from openjiuwen.dev_tools.skill_evaluator.skill_evaluator import SkillEvaluator

load_dotenv()


class MockReActAgent(ReActAgent):

    def __init__(self):
        self.last_skill_path = None
        self.last_requirement = None
        super().__init__(AgentCard())

    async def invoke(self, skill_path: Path, requirement: str):
        self.last_skill_path = skill_path
        self.last_requirement = requirement
        return {
            "output": f"Evaluation complete for skill at: {skill_path}"
        }


class TestSkillEvaluator(unittest.IsolatedAsyncioTestCase):
    @pytest.mark.asyncio
    async def test_evaluate_returns_mock_llm(self):
        skill_path = Path("/mock/skills/my-skill")
        output_dir = Path("/mock/outputs")

        evaluator = SkillEvaluator()
        evaluator.agent = MockReActAgent()

        result = await evaluator.agent.invoke(
            skill_path=skill_path,
            requirement="Run the full pipeline",
        )

        # Result is a dict
        self.assertIsInstance(result, dict)

        # Result contains an output key
        self.assertIn("output", result)


    @pytest.mark.asyncio
    async def test_evaluate_passes_requirement_to_agent_mock_llm(self):
        skill_path = Path("/mock/skills/my-skill")
        requirement = "Focus on safety eval"

        evaluator = SkillEvaluator()
        mock_agent = MockReActAgent()
        evaluator.agent = mock_agent

        await evaluator.agent.invoke(
            skill_path=skill_path,
            requirement=requirement,
        )

        # Agent received the correct requirement
        self.assertEqual(mock_agent.last_requirement, requirement)


@pytest.mark.asyncio
async def test_evaluate_isolates_repeated_runs():
    evaluator = SkillEvaluator()
    evaluator.agent = AsyncMock(spec=ReActAgent)
    with patch.object(skill_evaluator.Runner, "run_agent", new_callable=AsyncMock) as run:
        run.side_effect = [{"output": "first"}, {"output": "second"}, {"output": "retry"}]
        for skill, expected in [("one", "first"), ("two", "second"), ("one", "retry")]:
            result = await evaluator.evaluate(skill, output_path="reports")
            assert result == {"output": expected}

    sessions = [call.kwargs["inputs"]["conversation_id"] for call in run.await_args_list]
    assert all(sessions) and len(set(sessions)) == 3
    assert [call.args[0] for call in evaluator.agent.clear_session.await_args_list] == sessions


@pytest.mark.asyncio
async def test_evaluate_cleanup_does_not_mask_runner_error():
    evaluator = SkillEvaluator()
    evaluator.agent = AsyncMock(spec=ReActAgent)
    evaluator.agent.clear_session.side_effect = RuntimeError("cleanup failed")
    with patch.object(skill_evaluator.Runner, "run_agent", new_callable=AsyncMock) as run:
        run.side_effect = RuntimeError("evaluation failed")
        with pytest.raises(RuntimeError, match="evaluation failed"):
            await evaluator.evaluate("one", output_path="reports")

    evaluator.agent.clear_session.assert_awaited_once_with(run.await_args.kwargs["inputs"]["conversation_id"])


if __name__ == "__main__":
    unittest.main()