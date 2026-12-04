# -*- coding: utf-8 -*-
"""Unit tests for the PPO step data-alignment size.

``update_actor`` sends verl a global mini-batch of
``ppo_mini_batch_size * rollout.n``; the worker divides it by DP size, so the
batch must be a multiple of that product. Flooring only to
``ppo_mini_batch_size`` produced a batch (e.g. 208 rows) whose per-rank share
(52) was not a multiple of the per-rank mini-batch (16), and ``make_iterator``
aborted with ``52 % 16 != 0``.
"""

from types import SimpleNamespace

import pytest

pytest.importorskip("torch")

from openjiuwen.agent_evolving.agent_rl.rl_trainer import ppo_step  # noqa: E402
from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_executor import (  # noqa: E402
    BaseVerlTrainingExecutor,
)


def _executor(mini_batch: int, rollout_n: int) -> BaseVerlTrainingExecutor:
    """Executor stripped down to the config the size rule reads."""

    executor = BaseVerlTrainingExecutor.__new__(BaseVerlTrainingExecutor)
    executor.config = SimpleNamespace(
        actor_rollout_ref=SimpleNamespace(
            actor=SimpleNamespace(ppo_mini_batch_size=mini_batch),
            rollout=SimpleNamespace(n=rollout_n),
        )
    )
    return executor


def test_alignment_size_multiplies_mini_batch_by_rollout_n() -> None:
    """16 mini-batch x 4 rollouts -> 64-row floor; 208 aligns down to 192."""
    executor = _executor(mini_batch=16, rollout_n=4)

    assert executor.actor_global_mini_batch_size() == 64
    assert ppo_step._update_alignment_size(executor) == 64
    assert 223 // 64 * 64 == 192
    assert (192 // 4) % 16 == 0  # every DP rank gets whole mini-batches


def test_alignment_size_treats_missing_rollout_n_as_one() -> None:
    executor = _executor(mini_batch=16, rollout_n=None)

    assert executor.actor_global_mini_batch_size() == 16


def test_alignment_size_never_zero() -> None:
    executor = _executor(mini_batch=0, rollout_n=0)

    assert executor.actor_global_mini_batch_size() == 1


def test_alignment_size_falls_back_for_minimal_executors() -> None:
    """Duck-typed executors without the method keep the old attribute."""
    executor = SimpleNamespace(mini_batch_size=8)

    assert ppo_step._update_alignment_size(executor) == 8


class _CountingBatch:
    """Batch double whose slicing/reordering is observable."""

    def __init__(self, n: int) -> None:
        self._n = n
        self.batch = {}

    def __len__(self) -> int:
        return self._n

    def reorder(self, order) -> None:  # noqa: ANN001 - test double
        return None

    def __getitem__(self, index):  # noqa: ANN001 - test double
        if isinstance(index, slice):
            return _CountingBatch(len(range(*index.indices(self._n))))
        idx = index if isinstance(index, list) else list(index)
        return _CountingBatch(len(idx))


def test_alignment_skips_a_batch_smaller_than_one_update_unit() -> None:
    """Too few rows must skip the step, not abort the run.

    ``run_ppo_step`` already handles an empty aligned batch by recording
    ``training/skipped_empty_batch`` and returning; raising here would make
    that branch unreachable and turn a survivable small batch into a failed
    training step.
    """
    executor = _executor(mini_batch=16, rollout_n=4)  # alignment unit = 64
    metrics: dict = {}

    aligned = ppo_step._run_data_alignment(executor, _CountingBatch(63), metrics, {})

    assert len(aligned) == 0
    assert metrics["training/n_triplets_dropped_remainder"] == 63
    assert metrics["training/alignment_below_update_unit"] == 1


def test_alignment_keeps_a_batch_that_fills_one_update_unit() -> None:
    """The floor still applies when at least one unit remains."""
    executor = _executor(mini_batch=16, rollout_n=4)
    metrics: dict = {}

    aligned = ppo_step._run_data_alignment(executor, _CountingBatch(130), metrics, {})

    assert len(aligned) == 128
    assert metrics["training/n_triplets_dropped_remainder"] == 2
    assert "training/alignment_below_update_unit" not in metrics
