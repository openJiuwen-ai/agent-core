# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Discover optional PPT page-authoring skills installed on the host."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from openjiuwen.agent_evolving.utils import split_markdown_frontmatter
from openjiuwen.harness.rails import SkillUseRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import log_event
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.skills import PptSkillConfig


@dataclass(frozen=True)
class PptSkillMount:
    root: Path | None = None
    names: tuple[str, ...] = ()

    def rail(self) -> SkillUseRail:
        """Create an independent rail for an agent that has matching skills."""
        if self.root is None:
            raise ValueError("Cannot mount PPT skills without a matching directory")
        return SkillUseRail(
            skills_dir=str(self.root),
            skill_mode=SkillUseRail.SKILL_MODE_AUTO_LIST,
            include_tools=False,
            enabled_skills=list(self.names),
        )


def _host_root() -> Path:
    return Path("~/.jiuwenswarm/service_default/agent_default/agent/jiuwenclaw_workspace/skills")


def _matches(directory: Path, enabled: set[str]) -> bool:
    if enabled and directory.name not in enabled:
        return False
    manifest = directory / "SKILL.md"
    try:
        if not manifest.is_file():
            return False
        frontmatter, _ = split_markdown_frontmatter(manifest.read_text(encoding="utf-8-sig"))
        data = yaml.safe_load(frontmatter) if frontmatter else None
    except (OSError, ValueError, yaml.YAMLError):
        return False
    if not isinstance(data, dict):
        return False
    if not all(isinstance(data.get(key), str) and data[key].strip() for key in ("name", "description")):
        return False
    metadata = data.get("metadata")
    return bool(enabled) or (isinstance(metadata, dict) and metadata.get("ppt-rsi") == "html-slide")


def _discover(roots: tuple[str, ...], enabled: set[str], unavailable: list[str]) -> PptSkillMount:
    mount = PptSkillMount()
    for raw in roots:
        try:
            root = Path(raw).expanduser().resolve()
            children = sorted(root.iterdir(), key=lambda item: item.name)
        except (OSError, RuntimeError, ValueError):
            unavailable.append(raw)
            continue
        if mount.root is None:
            names = tuple(directory.name for directory in children if _matches(directory, enabled))
            if names:
                mount = PptSkillMount(root, names)
    return mount


def resolve_ppt_skills(config: PptSkillConfig | None = None) -> PptSkillMount:
    """Select configured local skills, falling back to the default host root."""
    config = config or PptSkillConfig()
    enabled = set(config.enabled_skills)
    unavailable: list[str] = []
    mount = _discover(config.directories, enabled, unavailable)
    configured_without_matches = bool(config.directories) and mount.root is None
    if mount.root is None:
        mount = _discover((str(_host_root()),), enabled, [])
    missing = sorted(enabled.difference(mount.names))
    if unavailable or missing or configured_without_matches:
        log_event(
            "ppt.skills.unavailable", "配置的 PPT 技能目录或技能未能全部匹配",
            level="WARNING", unavailable_directories=unavailable, missing_skills=missing,
            configured_without_matches=configured_without_matches,
        )
    elif mount.root is None:
        log_event("ppt.skills.unavailable", "未发现匹配的 PPT 技能，使用内置 HTML 规则")
    return mount
