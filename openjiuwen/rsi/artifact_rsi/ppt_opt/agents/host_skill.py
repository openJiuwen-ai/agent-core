# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Locate the mounted pptx-craft skill directory."""

from __future__ import annotations

from pathlib import Path


def host_skill_dir() -> Path:
    """Prefer the installed host skill, otherwise use the bundled skill."""
    installed = (
        Path.home()
        / ".jiuwenswarm"
        / "service_default"
        / "agent_default"
        / "agent"
        / "jiuwenclaw_workspace"
        / "skills"
        / "pptx-craft"
    )
    bundled = Path(__file__).resolve().parents[1] / "pptx-craft"
    return installed if (installed / "SKILL.md").is_file() else bundled


__all__ = ["host_skill_dir"]
