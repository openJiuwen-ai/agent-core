# -*- coding: utf-8 -*-
"""Unit tests for OfflineRLOptimizer (run_name, persistence, metrics, agent_factory, reward, config)."""


from unittest.mock import patch, MagicMock

import pytest
from pydantic import ValidationError

pytest.importorskip("ray")
pytest.importorskip("hydra")
pytest.importorskip("omegaconf")

from openjiuwen.agent_evolving.agent_rl.config.offline_config import (
    RLConfig,
    TrainingConfig,
    PersistenceConfig,
)
from openjiuwen.agent_evolving.agent_rl.optimizer.rl_optimizer import OfflineRLOptimizer
from openjiuwen.agent_evolving.agent_rl.offline.store.null_store import NullRolloutStore
from openjiuwen.agent_evolving.agent_rl.offline.store.file_store import FileRolloutStore
from openjiuwen.agent_evolving.agent_rl.offline.store.metrics_tracker import RLMetricsTracker
from openjiuwen.agent_evolving.agent_rl.verl_compat import get_reward_model_config


@pytest.fixture
def minimal_config():
    return RLConfig(training=TrainingConfig(experiment_name="exp_test", project_name="proj"))


def test_init_run_name_contains_experiment_and_timestamp(minimal_config):
    with patch("openjiuwen.agent_evolving.agent_rl.optimizer.rl_optimizer.datetime") as mdt:
        mdt.now.return_value.strftime.return_value = "20260304_120000"
        opt = OfflineRLOptimizer(minimal_config)
        assert "exp_test" in opt.run_name
        assert "20260304_120000" in opt.run_name


def test_build_persistence_disabled_returns_null_store(minimal_config):
    opt = OfflineRLOptimizer(minimal_config)
    opt.config.persistence.enabled = False
    store = opt._build_persistence(opt.config)
    assert isinstance(store, NullRolloutStore)


def test_build_persistence_enabled_returns_file_store(minimal_config, tmp_path):
    opt = OfflineRLOptimizer(minimal_config)
    opt.config.persistence.enabled = True
    opt.config.persistence.save_path = str(tmp_path)
    store = opt._build_persistence(opt.config)
    assert isinstance(store, FileRolloutStore)


def test_build_metrics_tracker_uses_project_and_run_name(minimal_config):
    with patch("openjiuwen.agent_evolving.agent_rl.optimizer.rl_optimizer.datetime") as mdt:
        mdt.now.return_value.strftime.return_value = "20260304_120000"
        opt = OfflineRLOptimizer(minimal_config)
    tracker = opt._build_metrics_tracker(opt.config)
    assert isinstance(tracker, RLMetricsTracker)
    assert tracker._init_kwargs["project_name"] == minimal_config.training.project_name
    assert opt.run_name in tracker._init_kwargs["experiment_name"]


def test_set_tools_and_resolve_agent_factory_returns_factory(minimal_config):
    opt = OfflineRLOptimizer(minimal_config)
    opt.set_tools([MagicMock(name="tool1")])
    with patch(
        "openjiuwen.agent_evolving.agent_rl.offline.runtime.agent_factory.build_agent_factory"
    ) as m:
        m.return_value = MagicMock()
        factory = opt._resolve_agent_factory()
        assert factory is m.return_value
        m.assert_called_once()


def test_resolve_agent_factory_custom_takes_precedence(minimal_config):
    opt = OfflineRLOptimizer(minimal_config)
    custom = MagicMock()
    opt.set_agent_factory(custom)
    assert opt._resolve_agent_factory() is custom


def test_register_reward_falls_back_to_the_function_name(minimal_config):
    """An empty name is not an error: register_reward falls back to __name__."""
    def my_reward(x):
        return 0

    opt = OfflineRLOptimizer(minimal_config)
    opt.register_reward(my_reward, name="")
    assert opt._reward_fn_name == "my_reward"


def test_empty_lora_adapter_is_detected_as_unusable(tmp_path) -> None:
    """verl 0.7 can write a valid safetensors file with no tensors.

    Its own collector only sees submodules it wrapped individually; with LoRA it
    wraps the leaf projections, so the layer-level lookup finds nothing and
    saves an empty dict. That file loads without error and yields a no-op
    adapter, so export has to treat "no keys" as absent.
    """
    torch = pytest.importorskip("torch")
    save_file = pytest.importorskip("safetensors.torch").save_file

    from openjiuwen.agent_evolving.agent_rl.optimizer.task_runner import OnlineTaskRunner

    empty = tmp_path / "empty.safetensors"
    save_file({}, str(empty))
    assert OnlineTaskRunner._safetensors_has_tensors(empty) is False

    populated = tmp_path / "populated.safetensors"
    save_file({"lora_A.weight": torch.zeros(2, 2)}, str(populated))
    assert OnlineTaskRunner._safetensors_has_tensors(populated) is True

    assert OnlineTaskRunner._safetensors_has_tensors(tmp_path / "missing.safetensors") is False


def test_rlconfig_training_required_raises_validation_error():
    with pytest.raises(ValidationError):
        RLConfig(training=None)


def test_reward_model_config_reads_both_verl_layouts() -> None:
    """0.9 nests reward_model under ``reward``; 0.7 keeps it top-level."""
    nested = {"reward_kwargs": {"num_examine": 0}}
    legacy = {"reward_kwargs": {"num_examine": 1}}

    assert get_reward_model_config({"reward": {"reward_model": nested}}) == nested
    assert get_reward_model_config({"reward_model": legacy}) == legacy
    assert get_reward_model_config({"reward": {}, "reward_model": legacy}) == legacy


def test_reward_model_config_reads_omegaconf_without_a_reward_key() -> None:
    """The fallback must work on the real config object, not just a dict.

    verl 0.7 has no top-level ``reward`` key. ``DictConfig.get`` returns None
    for a missing key once the config is non-struct (which ppo_config sets), so
    the fallback to the top-level ``reward_model`` has to hold there too -- a
    plain-dict test would not catch a regression that only shows up on
    DictConfig.
    """
    omega = pytest.importorskip("omegaconf")
    legacy = {"reward_kwargs": {"num_examine": 0}}

    cfg = omega.OmegaConf.create({"reward_model": legacy})
    omega.OmegaConf.set_struct(cfg, False)
    assert get_reward_model_config(cfg) == legacy

    nested_cfg = omega.OmegaConf.create({"reward": {"reward_model": legacy}})
    omega.OmegaConf.set_struct(nested_cfg, False)
    assert get_reward_model_config(nested_cfg) == legacy
