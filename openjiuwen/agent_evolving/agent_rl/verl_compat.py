# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""verl/ray compatibility helpers for the RL backend.

``openjiuwen.agent_rl`` was originally written against verl 0.7 + the
openyuanrong ``ray_adapter`` (Ascend/NPU). Two verl majors are supported:

- **0.7** keeps the distinct worker roles in ``workers.fsdp_workers`` and drives
  rollout sleep/wake through ``AgentLoopManager`` (``async_rollout_manager``).
- **0.9** moved the actor to ``workers.engine_workers``, dropped
  ``fsdp_workers``, and moved the rollout lifecycle to ``checkpoint_manager`` +
  ``llm_server_manager``. ``create_rl_sampler`` also moved from
  ``trainer.main_ppo`` to ``trainer.ppo.utils``.

This module owns those lookups so call sites stay readable. Nothing here
imports verl/ray at module import time (AGENTS.md: optional deps load on use).

This module covers verl-version differences only. The OpenYuanrong-vs-upstream
``ray`` choice is *not* a verl concern and lives in
``optimizer/rl_optimizer._ray()``.

The helpers fall into two groups, which matter when adding a verl version:

1. **verl symbol/config-shape moves** (``get_worker_classes`` /
   ``get_create_rl_sampler`` / ``get_rename_dict`` /
   ``get_reward_model_config`` / ``get_load_reward_manager`` /
   ``trainer_accepts_reward_fn``) — where a symbol or config node lives changed
   between verl majors, or a signature changed.
2. **Capability probes** (``has_replica_lifecycle`` /
   ``resolve_rollout_lifecycle`` / ``has_dedicated_critic`` /
   ``uses_tensordict_worker_api``) — runtime feature detection on an
   already-built trainer or module set.

A new verl release normally needs a change only in group 1: one more fallback
where the symbol moved to. Group 2 is independent of the version.

Host-level defaults (e.g. chunked prefill on CUDA vs Ascend) belong to
``config.offline_config``; they are not a verl-version concern.
"""

import importlib
import importlib.util
import inspect
from dataclasses import dataclass
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# Group 1 — verl symbol moves (the only group a new verl major normally touches)
# ---------------------------------------------------------------------------


def get_worker_classes() -> tuple[Any, Any, Any]:
    """Return ``(ActorRolloutRefWorker, AsyncActorRolloutRefWorker, CriticWorker)``.

    ``fsdp_workers`` is probed first on purpose: it exists on 0.7 (with the
    distinct async/critic workers) *and* ``engine_workers`` also exists there
    but only exports the actor, so preferring ``engine_workers`` would silently
    map the critic and async roles onto the actor class. On 0.9 ``fsdp_workers``
    is gone and one worker class serves all three roles.
    """

    try:
        from verl.workers.fsdp_workers import (
            ActorRolloutRefWorker,
            AsyncActorRolloutRefWorker,
            CriticWorker,
        )

        return ActorRolloutRefWorker, AsyncActorRolloutRefWorker, CriticWorker
    except ImportError:  # verl >= 0.9
        from verl.workers.engine_workers import ActorRolloutRefWorker

        return ActorRolloutRefWorker, ActorRolloutRefWorker, ActorRolloutRefWorker


def get_create_rl_sampler() -> Any:
    """Return verl's ``create_rl_sampler`` from its current or legacy module."""

    try:
        from verl.trainer.ppo.utils import create_rl_sampler
    except ImportError:  # verl < 0.9
        from verl.trainer.main_ppo import create_rl_sampler
    return create_rl_sampler


def get_rename_dict() -> Any:
    """Return verl's ``rename_dict``, or an equivalent when it is absent.

    ``verl.utils.py_functional.rename_dict`` exists on 0.7 and 0.9 but was not
    part of the module's public surface on every release in between, so callers
    used to carry a local re-implementation. Keep the fallback here instead: it
    is a version detail, and duplicating it in ``verl_executor`` made the
    compatibility surface hard to audit.
    """

    try:
        from verl.utils.py_functional import rename_dict
    except ImportError:  # pragma: no cover - depends on the installed verl

        def rename_dict(data: dict, prefix: str) -> dict:
            return {f"{prefix}{key}": value for key, value in data.items()}

    return rename_dict


def get_reward_model_config(config: Any) -> Any:
    """Return the reward-model config node regardless of verl's layout.

    verl 0.9 moved ``reward_model`` under ``reward``; 0.7 keeps it at the top
    level. Callers read the 0.9 location first and fall back so they never
    branch on the installed version.
    """
    # Pass an explicit default: a missing key must fall through to the other
    # layout, not raise, on whatever config object the caller hands us.
    reward = config.get("reward", None)
    nested = reward.get("reward_model", None) if hasattr(reward, "get") else None
    if nested is not None:
        return nested
    legacy = config.get("reward_model", None)
    return legacy if legacy is not None else {}


def get_load_reward_manager() -> Callable[..., Any]:
    """Return verl's ``load_reward_manager``, adapted to its two signatures.

    verl 0.7 takes ``num_examine`` as a required positional argument and reads
    ``config.reward_manager``; 0.9 removed the argument and reads
    ``config.reward.reward_manager`` (handled by ``get_reward_model_config``).
    The returned wrapper accepts ``num_examine`` on both, so the caller does not
    have to inspect the signature. ``num_examine`` controls how many samples the
    manager prints, so training and validation still ask for different values.
    """

    from verl.trainer.ppo.reward import load_reward_manager

    if "num_examine" in inspect.signature(load_reward_manager).parameters:

        def build(config: Any, tokenizer: Any, *, num_examine: int, **kwargs: Any) -> Any:
            return load_reward_manager(config, tokenizer, num_examine=num_examine, **kwargs)

        return build

    def build_without(config: Any, tokenizer: Any, *, num_examine: int, **kwargs: Any) -> Any:
        del num_examine
        return load_reward_manager(config, tokenizer, **kwargs)

    return build_without


def trainer_accepts_reward_fn(parent_init: Any) -> bool:
    """Return whether verl's trainer ctor still takes ``reward_fn``.

    0.7 passes per-sample reward functions in; 0.9 replaced them with a reward
    loop, so the parameters are gone. The call site builds the kwargs dict and
    only adds them on 0.7.
    """

    return "reward_fn" in inspect.signature(parent_init).parameters


def has_reward_model_worker(trainer: Any) -> bool:
    """Return whether *trainer* put the reward model in its own worker group.

    0.7 sets ``rm_wg`` when ``use_rm`` is on; 0.9 routes reward through the
    reward loop and never creates it. Callers use this instead of probing the
    attribute, which is what made the old ``hasattr`` check look like a version
    test.
    """

    return getattr(trainer, "rm_wg", None) is not None


# ---------------------------------------------------------------------------
# Group 2 — capability probes (runtime detection, version-independent)
# ---------------------------------------------------------------------------


def has_replica_lifecycle(trainer: Any) -> bool:
    """Return whether *trainer* exposes verl 0.9's replica lifecycle API.

    That API is ``checkpoint_manager`` (sleep/wake/update_weights) plus
    ``llm_server_manager.get_addresses()``. Both halves are required: 0.9 sets
    ``checkpoint_manager`` to ``None`` until ``init_workers`` populates it, and
    calling into a half-initialized trainer would fail with ``AttributeError``
    instead of the version error the caller raises. verl 0.7 has neither; it
    sleeps and wakes through ``async_rollout_manager`` instead, where
    ``wake_up()`` also performs the actor-to-rollout weight sync.
    """

    manager = getattr(trainer, "llm_server_manager", None)
    checkpoint_manager = getattr(trainer, "checkpoint_manager", None)
    return callable(getattr(manager, "get_addresses", None)) and callable(
        getattr(checkpoint_manager, "sleep_replicas", None)
    )


@dataclass(frozen=True)
class RolloutLifecycle:
    """Rollout sleep/wake primitives of one verl major.

    The two versions split the work differently, so either ``wake`` or
    ``sync_weights`` can be absent:

    - verl <= 0.7: ``wake_up()`` resumes the engine *and* syncs the actor
      weights, so ``sync_weights`` is ``None``.
    - verl >= 0.9: there is no supported wake of its own; ``update_weights``
      resumes weights and kv_cache, so it is both, and ``wake`` is ``None``.
    """

    sleep: Callable[[], Any]
    addresses: Callable[[], list]
    wake: Optional[Callable[[], Any]] = None
    sync_weights: Optional[Callable[[], Any]] = None


def resolve_rollout_lifecycle(trainer: Any) -> RolloutLifecycle:
    """Return the rollout lifecycle primitives of the installed verl.

    Capability detection stays here so executors call one version-neutral
    helper instead of carrying 0.7/0.9 branches.
    """
    if has_replica_lifecycle(trainer):
        return RolloutLifecycle(
            sleep=trainer.checkpoint_manager.sleep_replicas,
            addresses=lambda: list(trainer.llm_server_manager.get_addresses() or []),
            sync_weights=lambda: trainer.checkpoint_manager.update_weights(trainer.global_steps),
        )

    manager = getattr(trainer, "async_rollout_manager", None)
    sleep = getattr(manager, "sleep", None)
    wake = getattr(manager, "wake_up", None)
    addresses = getattr(manager, "server_addresses", None)
    if not callable(sleep) or not callable(wake) or addresses is None:
        from openjiuwen.core.common.exception.codes import StatusCode
        from openjiuwen.core.common.exception.errors import build_error

        raise build_error(
            StatusCode.AGENT_RL_DEPENDENCY_INIT_FAILED,
            error_msg=(
                "no rollout lifecycle API; expected checkpoint_manager + "
                "llm_server_manager (verl >= 0.9) or async_rollout_manager "
                "sleep/wake_up/server_addresses (verl <= 0.7)"
            ),
        )
    return RolloutLifecycle(sleep=sleep, addresses=lambda: list(addresses), wake=wake)


def has_dedicated_critic() -> bool:
    """Whether the installed verl ships a critic worker class of its own.

    0.9 folded every role into one worker class, so a critic-based advantage
    estimator (GAE) cannot be wired on it; the offline pipeline is GRPO-only.
    """

    actor, _, critic = get_worker_classes()
    return actor is not critic


def uses_tensordict_worker_api() -> bool:
    """Whether actor workers take TensorDict (verl >= 0.8) or DataProto.

    The padding helpers alone do not identify the version: 0.7 has them too,
    but its ``compute_log_prob`` still takes a ``DataProto``. ``fsdp_workers``
    is the module 0.8 moved away from, so its presence marks the old protocol.
    """
    try:
        if importlib.util.find_spec("verl.workers.fsdp_workers") is not None:
            return False
        from verl import DataProto

        padding = importlib.import_module("verl.workers.utils.padding")
        return (
            hasattr(DataProto, "to_tensordict")
            and hasattr(DataProto, "from_tensordict")
            and hasattr(padding, "left_right_2_no_padding")
            and hasattr(padding, "no_padding_2_padding")
        )
    except Exception:
        return False


__all__ = [
    "get_worker_classes",
    "get_create_rl_sampler",
    "get_rename_dict",
    "get_reward_model_config",
    "get_load_reward_manager",
    "trainer_accepts_reward_fn",
    "has_reward_model_worker",
    "has_replica_lifecycle",
    "RolloutLifecycle",
    "resolve_rollout_lifecycle",
    "has_dedicated_critic",
    "uses_tensordict_worker_api",
]
