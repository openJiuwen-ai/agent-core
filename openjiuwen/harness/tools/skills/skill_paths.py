# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Path helpers shared by ``skill_tool`` and ``list_skill``.

Skill paths are always produced with POSIX rules, as plain strings. A skill is
read through ``sys_operation``, which routes to the local filesystem in local
deployment or to a Linux sandbox in brain-hand separation. Uniform POSIX
joining keeps the same path string on every host OS: a Windows host accepts
forward slashes, and a Linux sandbox requires them.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from openjiuwen.core.single_agent.skills.skill_manager import Skill


def skill_directory_str(skill: Skill) -> str:
    """Return the skill directory as a POSIX path string.

    ``directory`` is normally a ``Path``; an entry built without model
    validation may carry a plain string instead, so it is normalised first.
    """
    return Path(str(skill.directory)).as_posix()


def build_skill_file_path(skill: Skill, relative_file_path: str) -> str:
    """Join ``relative_file_path`` onto ``skill.directory`` with POSIX rules.

    A backslash in ``relative_file_path`` can only have meant a separator there,
    so it is normalised to a forward slash before joining.
    """
    relative_parts = relative_file_path.replace("\\", "/").split("/")
    return str(PurePosixPath(skill_directory_str(skill)).joinpath(*relative_parts))


__all__ = [
    "build_skill_file_path",
    "skill_directory_str",
]
