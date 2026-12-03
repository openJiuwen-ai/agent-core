# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Path helpers shared by ``skill_tool`` and ``list_skill``.

A local skill is read through the host OS, so its paths follow the host path
rules. A remote skill (``Skill.remote``) is read inside a Linux sandbox, and
the brain side may run on any OS: on Windows ``str(Path("/workspace/skills/x"))``
yields ``\\workspace\\skills\\x``, which the sandbox cannot resolve. Remote
paths are therefore always produced with POSIX rules, as plain strings.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from openjiuwen.core.single_agent.skills.skill_manager import Skill


def is_remote_skill(skill: Any) -> bool:
    """Return whether ``skill`` lives in the sandbox rather than on the host."""
    return bool(getattr(skill, "remote", False))


def skill_directory_str(skill: Skill) -> str:
    """Return the skill directory as the string its host understands.

    ``directory`` is normally a ``Path``; an entry built without model
    validation may carry a plain string instead, so it is normalised first.
    """
    if is_remote_skill(skill):
        return Path(str(skill.directory)).as_posix()
    return str(skill.directory)


def build_skill_file_path(skill: Skill, relative_file_path: str) -> str:
    """Join ``relative_file_path`` onto ``skill.directory`` and return it as a string.

    Local skills keep the host OS join rules. Remote skills are joined with
    POSIX rules so the result is the same string on every host OS; a
    backslash in ``relative_file_path`` can only have meant a separator there.
    """
    if is_remote_skill(skill):
        relative_parts = relative_file_path.replace("\\", "/").split("/")
        return str(PurePosixPath(skill_directory_str(skill)).joinpath(*relative_parts))
    return str(Path(skill.directory) / relative_file_path)


__all__ = [
    "build_skill_file_path",
    "is_remote_skill",
    "skill_directory_str",
]
