# -*- coding: utf-8 -*-
"""Unit tests for the log_prob padding divisor in the verl training executor.

``prepare_micro_batches`` on every DP rank asserts
``size % micro_batch_size_per_gpu == 0``, while the executor used to pad to
``world_size`` only. A batch that was merely a DP multiple (220 rows over 4
ranks, micro batch 2) therefore crashed the training step with
"data size must be divisible by force_group_size * micro_batch_size_per_gpu".
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("torch")
pytest.importorskip("verl")

from openjiuwen.agent_evolving.agent_rl.rl_trainer import verl_executor  # noqa: E402
from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_executor import (  # noqa: E402
    BaseVerlTrainingExecutor,
)


def _executor(world_size: int, micro_batch: int | None) -> BaseVerlTrainingExecutor:
    """Build just enough of an executor to call the divisor helpers."""

    executor = BaseVerlTrainingExecutor.__new__(BaseVerlTrainingExecutor)
    executor.actor_rollout_wg = SimpleNamespace(world_size=world_size)
    executor.config = SimpleNamespace(
        actor_rollout_ref=SimpleNamespace(
            rollout=SimpleNamespace(log_prob_micro_batch_size_per_gpu=micro_batch)
        )
    )
    return executor


def test_divisor_multiplies_world_size_by_micro_batch() -> None:
    """4 ranks x micro batch 2 -> 8 rows, so 220 pads to 224 and stays divisible."""
    executor = _executor(world_size=4, micro_batch=2)

    assert executor._log_prob_size_divisor() == 8


def test_divisor_falls_back_to_one_when_unset() -> None:
    executor = _executor(world_size=4, micro_batch=None)

    assert executor._log_prob_size_divisor() == 4


def test_divisor_never_returns_zero() -> None:
    executor = _executor(world_size=0, micro_batch=0)

    assert executor._log_prob_size_divisor() == 1


def test_pad_for_log_prob_uses_the_combined_divisor() -> None:
    executor = _executor(world_size=4, micro_batch=2)
    batch = object()

    with patch.object(verl_executor, "pad_dataproto_to_divisor") as pad:
        pad.return_value = ("padded", 4)
        result = executor._pad_for_log_prob(batch)

    pad.assert_called_once_with(batch, 8)
    assert result == ("padded", 4)
