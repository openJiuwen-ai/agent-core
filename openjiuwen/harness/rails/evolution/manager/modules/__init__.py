# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Built-in EvolutionModule implementations."""

from openjiuwen.harness.rails.evolution.manager.modules.skill_create import (
    SKILL_CREATE_MODULE_ID,
    SkillCreateModule,
)
from openjiuwen.harness.rails.evolution.manager.modules.skill_evolution import (
    SKILL_EVOLUTION_MODULE_ID,
    SkillEvolutionModule,
)

__all__ = [
    "SKILL_CREATE_MODULE_ID",
    "SKILL_EVOLUTION_MODULE_ID",
    "SkillCreateModule",
    "SkillEvolutionModule",
]
