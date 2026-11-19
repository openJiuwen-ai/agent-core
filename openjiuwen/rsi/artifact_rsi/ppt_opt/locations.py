# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Locations for the native pptx skill and the local host runtime."""

from __future__ import annotations

from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent


def native_pptx_dir() -> Path:
    """User-local directory for the pptx host runtime."""
    return Path.home() / ".jiuwenswarm" / "pptx"


def relay_skill_dir() -> Path:
    """Native pptx-craft shipped beside this package, the same way relay-claw ships office-claw-skills."""
    return _PACKAGE / "pptx-craft"


def pptx_host_runtime_dir() -> Path:
    """Bundled pptx MCP runtime used by the local Node host."""
    return native_pptx_dir() / "host" / "runtime"
