# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Skill rail for skills that ship inside an extension package."""

from __future__ import annotations

import shutil
from pathlib import Path

from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail
from openjiuwen.harness.workspace.workspace import Workspace

_MOUNT_DIR = "package_skills"


class PackageSkillRail(SkillUseRail):
    """Expose skill directories that live in an extension package to one agent.

    A sub-agent reads skills through its sandbox, which covers its workspace
    but not the directory a package is installed in. Once the agent's
    workspace is known, the skills are copied into it and served from there.
    """

    def __init__(self, skill_dirs: list[str]) -> None:
        """Initialize the rail.

        Args:
            skill_dirs: Absolute skill directories, each holding a ``SKILL.md``.
        """
        sources = [Path(item).expanduser().resolve() for item in skill_dirs]
        names = [source.name for source in sources]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"package skills must have distinct directory names, got duplicates: {duplicates}")
        super().__init__(
            skills_dir=list(dict.fromkeys(str(source.parent) for source in sources)),
            skill_mode=self.SKILL_MODE_ALL,
        )
        self._sources = sources

    def fork_for_agent(self) -> "PackageSkillRail":
        """Return a separate rail for one sub-agent run; each run has its own workspace."""
        return PackageSkillRail([str(source) for source in self._sources])

    def set_workspace(self, workspace: Workspace) -> None:
        super().set_workspace(workspace)
        root = getattr(workspace, "root_path", None)
        if not root:
            return
        mount = Path(root) / _MOUNT_DIR
        for source in self._sources:
            shutil.copytree(source, mount / source.name, dirs_exist_ok=True)
        self.skills_dir = [str(mount)]


__all__ = ["PackageSkillRail"]
