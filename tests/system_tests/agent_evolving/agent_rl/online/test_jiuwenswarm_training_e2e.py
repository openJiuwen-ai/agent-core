from __future__ import annotations

import os
from pathlib import Path

import pytest

from .real_training_harness import RealOnlineRLTrainingSystem

pytestmark = [
    pytest.mark.level1,
    pytest.mark.skipif(
        os.getenv("RUN_ONLINE_RL_TRAINING_ST") != "1",
        reason="set RUN_ONLINE_RL_TRAINING_ST=1 to run the real GPU training ST",
    ),
]


def test_jiuwenswarm_training_improves_rewarded_policy(tmp_path: Path) -> None:
    # Jiuwenswarm has its own dependency set, so point the adapter at the
    # interpreter that can import it. Empty means "same interpreter as this
    # test", which is the setup the repository assumes.
    python_bin = os.getenv("JIUWENSWARM_PYTHON", "").strip() or None
    with RealOnlineRLTrainingSystem(tmp_path) as system:
        effect = system.train_and_measure("jiuwenswarm", python_bin=python_bin)

    assert effect.training_run_status == "succeeded"
    assert effect.trained_policy != effect.base_policy
    assert effect.lora_tensor_count > 0
    assert effect.lora_abs_max > 0.0
    assert effect.rewarded_samples > 0
    assert effect.unrewarded_samples > 0
    assert effect.preference_margin_gain > 0.0
    # The new Task must run on the freshly published policy: that is the
    # end-to-end activation path, and skipping it would let a LoRA publish
    # without ever being used.
    assert effect.post_policy_bound is True
    # Whether that Task answered a *fresh* problem correctly is reported, not
    # asserted: a small batch raises the logprob of the rewarded replies
    # without teaching the conversion itself, so generalisation is expected to
    # fail. The harness prints what the policy actually produced.
