# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Remote (sandbox) skills in ``list_skill`` output: POSIX paths on every host OS."""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest

from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.harness.tools.skills.list_skill import ListSkillTool

_REMOTE_ROOT = "/workspace/skills"


def _remote_skill(name: str) -> Skill:
    return Skill(
        name=name,
        description="remote skill",
        directory=f"{_REMOTE_ROOT}/{name}",
        remote=True,
    )


def _local_skill(directory: Path) -> Skill:
    return Skill(name=directory.name, description="local skill", directory=directory)


def _tool(skills: List[Skill]) -> ListSkillTool:
    return ListSkillTool(get_skills=lambda session=None: skills)


def test_remote_skill_entry_has_posix_paths_and_unchanged_keys():
    """``skill_md_path`` / ``directory`` of a remote skill carry no host separators."""
    remote = _remote_skill("sandbox-x")
    tool = _tool([remote])

    (entry,) = tool._dump_skills(tool._resolve_skills())

    assert entry == {
        "name": "sandbox-x",
        "description": "remote skill",
        "directory": f"{_REMOTE_ROOT}/sandbox-x",
        "skill_md_path": f"{_REMOTE_ROOT}/sandbox-x/SKILL.md",
    }
    assert "\\" not in entry["skill_md_path"]
    # ``Skill.asdict()`` itself keeps its historical output.
    assert remote.asdict() == {
        "name": "sandbox-x",
        "description": "remote skill",
        "directory": str(Path(_REMOTE_ROOT) / "sandbox-x"),
    }


def test_local_skill_entry_is_unchanged(tmp_path: Path):
    """A local skill is still dumped with the host join rules."""
    local_dir = tmp_path / "local-skill"
    local = _local_skill(local_dir)

    (entry,) = _tool([local])._dump_skills([local])

    assert entry == {
        "name": "local-skill",
        "description": "local skill",
        "directory": str(local_dir),
        "skill_md_path": str(local_dir / "SKILL.md"),
    }


@pytest.mark.asyncio
async def test_list_skill_invoke_returns_remote_path_without_backslash(tmp_path: Path):
    """The end-to-end ``list_skill`` result exposes sandbox paths in POSIX form."""
    local_dir = tmp_path / "local-skill"
    local_dir.mkdir()
    tool = _tool([_remote_skill("sandbox-x"), _local_skill(local_dir)])

    result = await tool.invoke({"query": ""})

    assert result.success is True, result.error
    remote_entry, local_entry = result.data["skills"]
    assert remote_entry["skill_md_path"] == f"{_REMOTE_ROOT}/sandbox-x/SKILL.md"
    assert "\\" not in remote_entry["skill_md_path"]
    assert "\\" not in remote_entry["directory"]
    assert local_entry["skill_md_path"] == str(local_dir / "SKILL.md")
