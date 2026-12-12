from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from openjiuwen.agent_evolving.agent_rl.online.backends.rl.ppo_config import _apply_env_overrides
from openjiuwen.agent_evolving.agent_rl.online.backends.rl.trainer import PPOTrainingExecutor
from openjiuwen.agent_evolving.agent_rl.online.training_runner import TrainingArtifact
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ExecutionError


@dataclass
class _Version:
    version: str
    path: str


class _LoRARepository:
    def __init__(self) -> None:
        self.latest: _Version | None = None

    def list_versions(self, model_id: str) -> list[_Version]:
        assert model_id == "model-1"
        return [_Version("v1", "/loras/model-1/v1")]

    def get_latest(self, model_id: str) -> _Version | None:
        assert model_id == "model-1"
        return self.latest


class _CancelableExecutor(PPOTrainingExecutor):
    def __init__(self, repository: _LoRARepository) -> None:
        super().__init__(
            base_model_path="/models/base",
            lora_repo=repository,
            nproc_per_node=1,
            training_gpu_ids="",
            ppo_config_path=None,
        )
        self.started = threading.Event()
        self.finished = threading.Event()
        self.release = threading.Event()

    def _run_ppo_training_sync(self, **kwargs):
        del kwargs
        self.started.set()
        self.release.wait(timeout=5)
        self.finished.set()
        raise RuntimeError("actor stopped")

    def close(self) -> None:
        self.release.set()


@pytest.mark.asyncio
async def test_train_uses_parent_snapshot_and_returns_repository_version() -> None:
    repository = _LoRARepository()
    executor = PPOTrainingExecutor(
        base_model_path="/models/base",
        lora_repo=repository,
        nproc_per_node=1,
        training_gpu_ids="",
        ppo_config_path=None,
    )
    calls: list[dict] = []

    async def train_batch(**kwargs):
        calls.append(kwargs)
        repository.latest = _Version("v2", "/loras/model-1/v2")
        return repository.latest.path

    executor.train_batch = train_batch

    artifact = await executor.train(
        training_run_id="run-1",
        model_id="model-1",
        samples=[{"sample_id": "sample-1"}],
        init_lora_name="model-1:v1",
        init_lora_path="/loras/model-1/v1",
    )

    assert artifact == TrainingArtifact("model-1:v2", "/loras/model-1/v2")
    assert calls == [
        {
            "user_id": "model-1",
            "samples": [{"sample_id": "sample-1"}],
            "training_count": 2,
            "tmp_root": "/tmp/agent_rl_online",
            "init_lora_name": "model-1:v1",
            "init_lora_path": "/loras/model-1/v1",
        }
    ]


@pytest.mark.asyncio
async def test_cancel_waits_until_background_ppo_has_stopped() -> None:
    executor = _CancelableExecutor(_LoRARepository())
    training = asyncio.create_task(
        executor.train(
            training_run_id="run-1",
            model_id="model-1",
            samples=[{"sample_id": "sample-1"}],
            init_lora_name="base",
            init_lora_path="",
        )
    )
    assert await asyncio.to_thread(executor.started.wait, 2)

    await executor.cancel("run-1")

    assert executor.finished.is_set()
    with pytest.raises(ExecutionError, match="actor stopped") as exc_info:
        await training
    assert exc_info.value.status is StatusCode.AGENT_RL_PPO_EXECUTION_ERROR
    assert isinstance(exc_info.value.cause, RuntimeError)


@pytest.mark.asyncio
async def test_cancel_reports_false_when_the_worker_does_not_settle(monkeypatch) -> None:
    """A True from cancel() tells the caller it can skip cancelling the task.

    If the worker thread is stuck in a stage with no cancellation check, saying
    True would block the stop request for the whole run and leave a CANCELED Run
    whose LoRA still gets published. It must report False so the caller falls
    back to cancelling the task.
    """
    from openjiuwen.agent_evolving.agent_rl.online.backends.rl import trainer as trainer_module

    monkeypatch.setattr(trainer_module, "CANCEL_WAIT_SECONDS", 0.2)

    class _StuckExecutor(PPOTrainingExecutor):
        def __init__(self) -> None:
            super().__init__(
                base_model_path="/models/base",
                lora_repo=_LoRARepository(),
                nproc_per_node=1,
                training_gpu_ids="",
                ppo_config_path=None,
            )
            self.started = threading.Event()
            self.release = threading.Event()

        def _run_ppo_training_sync(self, **kwargs):
            del kwargs
            self.started.set()
            # Never reaches a cancellation check.
            self.release.wait(timeout=10)

        def close(self) -> None:
            pass

    executor = _StuckExecutor()
    training = asyncio.create_task(
        executor.train(
            training_run_id="run-1",
            model_id="model-1",
            samples=[{"sample_id": "sample-1"}],
            init_lora_name="base",
            init_lora_path="",
        )
    )
    assert await asyncio.to_thread(executor.started.wait, 2)

    settled = await executor.cancel("run-1")

    assert settled is False
    executor.release.set()
    training.cancel()
    with pytest.raises((asyncio.CancelledError, Exception)):
        await training


def test_online_ppo_preserves_captured_old_logprobs() -> None:
    torch = pytest.importorskip("torch")

    from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_converter import VerlDataProtoConverter
    from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_executor import BaseVerlTrainingExecutor

    batch = VerlDataProtoConverter(pad_token_id=0).convert_samples(
        [
            {
                "sample_id": "sample-1",
                "trajectory": {
                    "prompt_ids": [1],
                    "response_ids": [2, 3],
                    "response_logprobs": [-0.25, -0.5],
                },
                "judge": {"score": 1.0},
            }
        ]
    )
    expected = torch.tensor([[-0.25, -0.5]])
    executor = SimpleNamespace(
        actor_rollout_wg=SimpleNamespace(world_size=1),
        pad_size=None,
        preserve_provided_old_log_probs=True,
        # Duck-typed stand-in for the base class helper the padding step calls.
        _pad_for_log_prob=lambda batch: (batch, None),
    )

    result = BaseVerlTrainingExecutor.compute_old_log_prob(executor, batch, {})

    assert torch.equal(result.batch["old_log_probs"], expected)


def test_online_ppo_actor_learning_rate_can_be_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in tuple(os.environ):
        if name.startswith("ONLINE_RL_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("ONLINE_RL_ACTOR_LEARNING_RATE", "0.0001")
    config = {"actor_rollout_ref": {"actor": {"optim": {"lr": 0.00001}}}}

    _apply_env_overrides(config)

    assert config["actor_rollout_ref"]["actor"]["optim"]["lr"] == pytest.approx(0.0001)


def test_converter_places_outcome_reward_on_the_last_response_token() -> None:
    """A terminal reward is one outcome, not a per-token bonus.

    verl's own reward managers and the offline batch builder both write the
    score to ``valid_response_length - 1``. Broadcasting it over the response
    makes a longer reply collect more total reward, which trains verbosity.
    """
    torch = pytest.importorskip("torch")

    from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_converter import VerlDataProtoConverter

    batch = VerlDataProtoConverter(pad_token_id=0).convert_samples(
        [
            {
                "sample_id": "short",
                "trajectory": {
                    "prompt_ids": [1],
                    "response_ids": [2, 3],
                    "response_logprobs": [-0.25, -0.5],
                },
                "judge": {"score": 1.0},
            },
            {
                "sample_id": "long",
                "trajectory": {
                    "prompt_ids": [1],
                    "response_ids": [4, 5, 6, 7],
                    "response_logprobs": [-0.1, -0.2, -0.3, -0.4],
                },
                "judge": {"score": 0.0},
            },
        ]
    )

    scores = batch.batch["token_level_scores"]
    assert torch.equal(scores[0], torch.tensor([0.0, 1.0, 0.0, 0.0]))
    assert torch.equal(scores[1], torch.zeros(4))
    # Total reward must not scale with response length.
    assert float(scores.sum(dim=1)[0]) == pytest.approx(1.0)


def test_legacy_scheduler_import_paths_still_resolve() -> None:
    """The published ``online.scheduler.*`` paths must keep working.

    The implementation moved to ``online/backends`` so the PPO and SFT adapters
    sit side by side, but the old paths were released. They resolve to the same
    objects, so callers that still import from them keep working.
    """
    from openjiuwen.agent_evolving.agent_rl.online.backends.plugins import EvalResult as NewEvalResult
    from openjiuwen.agent_evolving.agent_rl.online.backends.rl.ppo_config import (
        compose_online_ppo_config as new_compose,
    )
    from openjiuwen.agent_evolving.agent_rl.online.backends.rl.trainer import (
        PPOTrainingExecutor as NewExecutor,
    )
    from openjiuwen.agent_evolving.agent_rl.online.scheduler import PPOTrainingExecutor as LegacyPackage
    from openjiuwen.agent_evolving.agent_rl.online.scheduler.plugins import EvalResult as LegacyEvalResult
    from openjiuwen.agent_evolving.agent_rl.online.scheduler.ppo_config import (
        compose_online_ppo_config as legacy_compose,
    )
    from openjiuwen.agent_evolving.agent_rl.online.scheduler.ppo_executor import (
        PPOTrainingExecutor as LegacyModule,
    )

    assert LegacyPackage is NewExecutor
    assert LegacyModule is NewExecutor
    assert legacy_compose is new_compose
    assert LegacyEvalResult is NewEvalResult


def test_cancelled_before_the_actor_exists_stops_before_training() -> None:
    """cancel() cannot kill an actor that was never created.

    While the worker thread is still starting Ray there is nothing to kill, so
    the thread has to notice the request itself. Without that check the whole
    PPO job runs to completion and cancel() only returns afterwards, leaving a
    CANCELED Run whose LoRA was published anyway.
    """
    pytest.importorskip("torch")

    from openjiuwen.agent_evolving.agent_rl.online.backends.rl.ppo_engine import PPOBatchEngine

    engine = PPOBatchEngine(
        base_model_path="/models/base",
        lora_repo=None,
        nproc_per_node=1,
        training_gpu_ids="",
        ppo_config_path=None,
    )

    # Simulate the startup window: cancel requested before any actor exists.
    engine._cancel_requested = True
    with pytest.raises(asyncio.CancelledError):
        engine._raise_if_cancelled("startup")

    # And the normal path stays a no-op.
    engine._cancel_requested = False
    engine._raise_if_cancelled("startup")


def test_converter_drops_a_sample_whose_response_mask_is_all_zero() -> None:
    """An all-zero response mask leaves no valid position for the reward.

    Such a sample contributes nothing to the loss, so it is dropped like any
    other unusable sample instead of failing the whole batch. The remaining
    sample must still train.
    """
    pytest.importorskip("torch")

    from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_converter import VerlDataProtoConverter

    batch = VerlDataProtoConverter(pad_token_id=0).convert_samples(
        [
            {
                "sample_id": "masked-out",
                "trajectory": {
                    "prompt_ids": [1, 2],
                    "response_ids": [3, 4],
                    "response_mask": [1, 1, 0, 0],
                    "response_logprobs": [0.0, 0.0],
                },
                "judge": {"score": 1.0},
            },
            {
                "sample_id": "usable",
                "trajectory": {
                    "prompt_ids": [5],
                    "response_ids": [6, 7],
                    "response_logprobs": [-0.1, -0.2],
                },
                "judge": {"score": 1.0},
            },
        ]
    )

    # Only the usable sample survives, and it keeps its reward.
    assert batch.batch["input_ids"].shape[0] == 2 - 1
    scores = batch.batch["token_level_scores"]
    assert float(scores.sum()) == pytest.approx(1.0)


def test_factory_builds_the_ppo_training_executor() -> None:
    """The factory must build the adapter that owns the Run lifecycle.

    ``PPOTrainingExecutor`` is the only PPO adapter; it carries the
    background-task bookkeeping that ``cancel`` and ``check_health`` rely on.
    """
    from openjiuwen.agent_evolving.agent_rl.online.backends.rl.trainer import (
        PPOTrainingExecutor as TrainerPath,
    )
    from openjiuwen.agent_evolving.agent_rl.online.core.factory import build_training_executor

    executor = build_training_executor(
        train_backend="PPO",
        base_model_path="/base/model",
        lora_repo=None,
        notifier=None,
        training_gpu_ids="",
        nproc_per_node=1,
    )
    assert isinstance(executor, TrainerPath)
    # `train` is the method training_runner calls; an adapter without it broke
    # the online PPO path before. Asserting it here is what keeps a future
    # refactor from pointing the factory back at an incomplete class.
    assert callable(getattr(executor, "train", None))
    assert callable(getattr(executor, "cancel", None))
    assert callable(getattr(executor, "check_health", None))
