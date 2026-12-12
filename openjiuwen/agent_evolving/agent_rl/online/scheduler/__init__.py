# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Compatibility wrapper for the PPO adapter.

The implementation moved to ``online/backends/rl/trainer.py`` so that the PPO
and SFT Run adapters live side by side. This package keeps the published import
paths working; new code should import from ``backends`` directly.
"""

from ..backends.rl.trainer import PPOTrainingExecutor

__all__ = ["PPOTrainingExecutor"]
