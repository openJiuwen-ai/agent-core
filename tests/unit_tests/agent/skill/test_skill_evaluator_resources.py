# -*- coding: utf-8 -*-
"""Regression tests for the built-in SkillEvaluator skills."""

import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from openjiuwen.dev_tools.skill_evaluator import skill_evaluator


def test_evaluator_skill_files_are_packaged():
    repo_root = Path(__file__).resolve().parents[4]
    with (repo_root / "pyproject.toml").open("rb") as stream:
        patterns = tomllib.load(stream)["tool"]["setuptools"]["package-data"]["openjiuwen"]

    assert "dev_tools/skill_evaluator/skills/*/SKILL.md" in patterns


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [None, "custom"])
async def test_evaluator_skill_directory_outside_repo(tmp_path, monkeypatch, override):
    monkeypatch.chdir(tmp_path)
    if override is None:
        monkeypatch.delenv("SKILLS_DIR", raising=False)
        expected = Path(skill_evaluator.__file__).resolve().parent / "skills"
        assert (expected / "skill_eval_pipeline" / "SKILL.md").is_file()
    else:
        monkeypatch.setenv("SKILLS_DIR", override)
        expected = tmp_path.resolve() / override
        expected.mkdir()

    with (
        patch.object(skill_evaluator, "load_dotenv"),
        patch.object(skill_evaluator, "Runner"),
        patch.object(skill_evaluator, "ReActAgent", autospec=True),
    ):
        evaluator = skill_evaluator.SkillEvaluator()
        await evaluator.create_agent()

    evaluator.agent.register_skill.assert_awaited_once_with(str(expected))
