# -*- coding: utf-8 -*-
"""Regression tests for the built-in SkillEvaluator skills."""

import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from openjiuwen.dev_tools.skill_evaluator import skill_evaluator


def test_evaluator_skill_files_are_packaged(tmp_path):
    # Build just the evaluator with the project's package discovery and data rules.
    repo_root = Path(__file__).resolve().parents[4]
    evaluator = "openjiuwen/dev_tools/skill_evaluator"
    shutil.copytree(repo_root / evaluator, tmp_path / evaluator, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "README.md", "openjiuwen/__init__.py", "openjiuwen/dev_tools/__init__.py"):
        shutil.copyfile(repo_root / name, tmp_path / name)

    subprocess.run(
        [sys.executable, "-I", "-c", "from setuptools.build_meta import build_wheel; build_wheel('dist')"],
        cwd=tmp_path,
        check=True,
        timeout=60,
    )
    required = {
        "skill_eval_pipeline/SKILL.md",
        "skill_judge/SKILL.md",
        "skill_safety_judge/SKILL.md",
        "skill_tester/SKILL.md",
        "skill_tester/scripts/run_eval_query.py",
    }
    with ZipFile(next((tmp_path / "dist").glob("*.whl"))) as wheel:
        missing = {f"{evaluator}/skills/{path}" for path in required} - set(wheel.namelist())
    assert not missing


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
