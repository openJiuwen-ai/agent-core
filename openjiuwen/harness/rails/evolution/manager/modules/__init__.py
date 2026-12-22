# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Built-in EvolutionModule implementations."""

from importlib import import_module
from typing import TYPE_CHECKING

from openjiuwen.harness.rails.evolution.manager.modules.skill_create import (
    SKILL_CREATE_MODULE_ID,
    SkillCreateModule,
)
from openjiuwen.harness.rails.evolution.manager.modules.skill_evolution import (
    SKILL_EVOLUTION_MODULE_ID,
    SkillEvolutionModule,
)

if TYPE_CHECKING:
    from openjiuwen.harness.rails.evolution.manager.modules.ttse import (
        TTSE_COMMIT_TOOL_NAME,
        TTSE_MODULE_ID,
        TTSEEvolutionModule,
    )

__all__ = [
    "SKILL_CREATE_MODULE_ID",
    "SKILL_EVOLUTION_MODULE_ID",
    "TTSE_COMMIT_TOOL_NAME",
    "TTSE_MODULE_ID",
    "SkillCreateModule",
    "SkillEvolutionModule",
    "TTSEEvolutionModule",
]

_LAZY_ATTRS = {
    "TTSE_COMMIT_TOOL_NAME": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSE_COMMIT_TOOL_NAME",
    ),
    "TTSE_MODULE_ID": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSE_MODULE_ID",
    ),
    "TTSEEvolutionModule": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSEEvolutionModule",
    ),
}


def __getattr__(name: str):
    """Load optional built-in evolution modules on demand."""
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__():
    return sorted({*globals().keys(), *_LAZY_ATTRS})
