# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Runtime dependency lookups shared by the RL optimizer and its task runners.

These live below both ``optimizer/rl_optimizer.py`` and
``optimizer/task_runner.py`` so neither has to import the other just to resolve
an optional dependency. Nothing here imports ray at module import time
(AGENTS.md: optional deps load on use).
"""

from typing import Any


def get_ray() -> Any:
    """Return the ray module, preferring the OpenYuanrong ``ray_adapter`` shim.

    ``ray_adapter`` is the OpenYuanrong replacement for ray; it is not published
    on PyPI, so a host without OpenYuanrong falls back to upstream ``ray``.
    """
    try:
        import ray_adapter as ray
    except ModuleNotFoundError:  # x86 hosts without openyuanrong
        import ray
    return ray


def get_ray_job_config_env_var() -> str:
    """Return the env-var name carrying the ray job config JSON."""
    try:
        from ray_adapter._private.runtime_env.constants import RAY_JOB_CONFIG_JSON_ENV_VAR
    except ModuleNotFoundError:
        from ray._private.runtime_env.constants import RAY_JOB_CONFIG_JSON_ENV_VAR
    return RAY_JOB_CONFIG_JSON_ENV_VAR


__all__ = ["get_ray", "get_ray_job_config_env_var"]
