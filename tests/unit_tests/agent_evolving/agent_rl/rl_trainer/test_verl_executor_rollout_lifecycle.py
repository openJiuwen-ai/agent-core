# -*- coding: utf-8 -*-
"""Unit tests for the dual-version rollout lifecycle dispatch.

verl 0.7 drives rollout sleep/wake through ``async_rollout_manager``, whose
``wake_up()`` also syncs the actor weights, and exposes ``server_addresses``.
verl 0.9 moved the cycle to ``checkpoint_manager``: ``update_weights()`` is what
resumes weights/kv_cache, so it is the wake, and addresses come from
``llm_server_manager.get_addresses()``.
"""

import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("torch")
pytest.importorskip("verl")

from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_executor import (  # noqa: E402
    OfflineVerlTrainingExecutor,
)
from openjiuwen.agent_evolving.agent_rl.verl_compat import (  # noqa: E402
    get_worker_classes,
    has_dedicated_critic,
    has_replica_lifecycle,
    uses_tensordict_worker_api,
)
from openjiuwen.core.common.exception.errors import BaseError  # noqa: E402


def _executor(**attrs):
    executor = OfflineVerlTrainingExecutor.__new__(OfflineVerlTrainingExecutor)
    for key, value in attrs.items():
        setattr(executor, key, value)
    return executor


def _replica_trainer(addresses=("127.0.0.1:8000",)):
    checkpoint_manager = MagicMock()
    llm_server_manager = MagicMock()
    llm_server_manager.get_addresses.return_value = list(addresses)
    return _executor(
        checkpoint_manager=checkpoint_manager,
        llm_server_manager=llm_server_manager,
        async_rollout_manager=None,
        global_steps=7,
    )


def _async_manager_trainer(addresses=("127.0.0.1:9000",)):
    return _executor(
        async_rollout_manager=SimpleNamespace(
            sleep=MagicMock(),
            wake_up=MagicMock(),
            server_addresses=list(addresses),
        ),
        global_steps=7,
    )


def test_has_replica_lifecycle_distinguishes_the_two_layouts() -> None:
    assert has_replica_lifecycle(_replica_trainer()) is True
    assert has_replica_lifecycle(_async_manager_trainer()) is False


def test_has_replica_lifecycle_rejects_half_initialized_trainer() -> None:
    """0.9 sets checkpoint_manager=None until init_workers; that is not usable."""
    half = _executor(
        checkpoint_manager=None,
        llm_server_manager=MagicMock(),
        async_rollout_manager=None,
    )

    assert has_replica_lifecycle(half) is False


def test_replica_lifecycle_sleeps_through_checkpoint_manager() -> None:
    executor = _replica_trainer()

    executor.sleep_rollout()

    executor.checkpoint_manager.sleep_replicas.assert_called_once_with()


def test_replica_lifecycle_wakes_by_syncing_weights_only() -> None:
    """0.9 has no supported wake: update_weights resumes weights and kv_cache."""
    executor = _replica_trainer(addresses=("a:1", "b:2"))

    addresses = executor.wake_up_rollout()

    executor.checkpoint_manager.wake_up_replicas.assert_not_called()
    executor.checkpoint_manager.update_weights.assert_called_once_with(7)
    assert addresses == ["a:1", "b:2"]


def test_failed_weight_sync_is_fatal() -> None:
    """Stale rollout weights would train silently on the wrong policy."""
    executor = _replica_trainer()
    executor.checkpoint_manager.update_weights.side_effect = RuntimeError("nccl")

    with pytest.raises(BaseError, match="sync actor weights"):
        executor.wake_up_rollout()


def test_async_manager_layout_sleeps_without_touching_checkpoint_manager() -> None:
    executor = _async_manager_trainer()

    executor.sleep_rollout()

    executor.async_rollout_manager.sleep.assert_called_once_with()
    assert not hasattr(executor, "checkpoint_manager")


def test_async_manager_layout_wakes_and_returns_addresses() -> None:
    """0.7 syncs weights inside wake_up(), so no update_weights call is made."""
    executor = _async_manager_trainer(addresses=["c:3"])

    addresses = executor.wake_up_rollout()

    executor.async_rollout_manager.wake_up.assert_called_once_with()
    assert addresses == ["c:3"]


def test_unknown_lifecycle_fails_loudly_instead_of_returning_no_backends() -> None:
    executor = _executor(async_rollout_manager=None, global_steps=0)

    with pytest.raises(BaseError, match="0.7"):
        executor.sleep_rollout()
    with pytest.raises(BaseError, match="0.7"):
        executor.wake_up_rollout()


def test_worker_classes_prefer_fsdp_workers_when_it_exists(monkeypatch) -> None:
    """verl 0.7 ships both modules; only fsdp_workers has the distinct roles."""

    class _Actor:
        pass

    class _AsyncActor(_Actor):
        pass

    class _Critic:
        pass

    fake = types.ModuleType("verl.workers.fsdp_workers")
    fake.ActorRolloutRefWorker = _Actor
    fake.AsyncActorRolloutRefWorker = _AsyncActor
    fake.CriticWorker = _Critic
    monkeypatch.setitem(sys.modules, "verl.workers.fsdp_workers", fake)

    assert get_worker_classes() == (_Actor, _AsyncActor, _Critic)
    assert has_dedicated_critic() is True


def test_worker_classes_collapse_to_one_class_without_fsdp_workers(monkeypatch) -> None:
    """verl 0.9 dropped fsdp_workers; one worker class serves all three roles."""
    monkeypatch.setitem(sys.modules, "verl.workers.fsdp_workers", None)

    from verl.workers.engine_workers import ActorRolloutRefWorker

    actor, async_actor, critic = get_worker_classes()
    assert actor is async_actor is critic is ActorRolloutRefWorker
    assert has_dedicated_critic() is False


def test_tensordict_worker_api_is_version_exact(monkeypatch) -> None:
    """0.7 has the tensordict helpers but its workers still take DataProto."""
    monkeypatch.setitem(sys.modules, "verl.workers.fsdp_workers", types.ModuleType("x"))

    assert uses_tensordict_worker_api() is False


def test_rename_dict_uses_verl_when_available() -> None:
    """The compat helper must not shadow verl's own implementation."""
    from openjiuwen.agent_evolving.agent_rl.verl_compat import get_rename_dict

    fn = get_rename_dict()
    assert fn({"a": 1, "b": 2}, "x/") == {"x/a": 1, "x/b": 2}


def test_rename_dict_falls_back_when_verl_lacks_it(monkeypatch) -> None:
    """Older releases lack the symbol; the local fallback must match it."""
    from openjiuwen.agent_evolving.agent_rl import verl_compat

    monkeypatch.setitem(sys.modules, "verl.utils.py_functional", None)

    fn = verl_compat.get_rename_dict()
    assert fn({"k": 3}, "p/") == {"p/k": 3}


