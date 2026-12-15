# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic cancellation through the real engine, executor and runner."""

import asyncio
import sys
import threading
from types import SimpleNamespace

import pytest

from openjiuwen.agent_evolving.agent_rl.online.backends.rl.trainer import PPOTrainingExecutor
from openjiuwen.agent_evolving.agent_rl.online.training_runner import RunStage, RunStatus, TrainingRunner
from openjiuwen.agent_evolving.agent_rl.storage.trajectory_store import InMemoryTrajectoryStore
from tests.unit_tests.agent_evolving.agent_rl.online.support import InMemoryRedis
from tests.unit_tests.agent_evolving.agent_rl.online.test_training_runner import _FakeActivator, _save_samples


class _Batch:
    batch = {"prompts": SimpleNamespace(shape=[1, 1]), "responses": SimpleNamespace(shape=[1, 1])}
    meta_info = {}

    def __len__(self) -> int:
        return 1


class _Converter:
    def __init__(self, **kwargs: object) -> None:
        pass

    def convert_samples(self, samples: list[dict]) -> _Batch:
        return _Batch()


class _Repository:
    def __init__(self, gate: str, entered: threading.Event, release: threading.Event) -> None:
        self.gate = gate
        self.entered = entered
        self.release = release
        self.versions = []

    def publish(self, request: object) -> SimpleNamespace:
        if self.gate == "publish":
            self.entered.set()
            assert self.release.wait(5)
        version = SimpleNamespace(version="v1", path="/isolated/lora/v1")
        self.versions.append(version)
        return version

    def list_versions(self, model_id: str) -> list:
        return self.versions[:]

    def get_latest(self, model_id: str) -> SimpleNamespace | None:
        return self.versions[-1] if self.versions else None


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["init", "export", "publish"])
@pytest.mark.parametrize("cancel_mode", ["stop", "task"])
async def test_cancel_gate_preserves_sample_and_artifact_ownership(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    gate: str,
    cancel_mode: str,
) -> None:
    """Before publication cancellation wins; afterwards the artifact owns the batch."""
    entered = threading.Event()
    release = threading.Event()
    repo = _Repository(gate, entered, release)
    executor = PPOTrainingExecutor(
        base_model_path="/isolated/model", lora_repo=repo, nproc_per_node=1,
        training_gpu_ids="", ppo_config_path=None,
    )

    def export(*args: object) -> str:
        if gate == "export":
            entered.set()
            assert release.wait(5)
        return "/isolated/export"

    actor = SimpleNamespace(
        train_on_batch=SimpleNamespace(remote=lambda batch: {}),
        export_lora=SimpleNamespace(remote=export),
    )

    def initialize(*, init_lora_adapter_path: str = "") -> None:
        if gate == "init":
            entered.set()
            assert release.wait(5)
        executor._ppo_runner = actor
        executor._ppo_config = SimpleNamespace(data={})

    monkeypatch.setattr(executor, "_init_ppo_trainer", initialize)
    monkeypatch.setattr(executor, "close", lambda: setattr(executor, "_ppo_runner", None))
    monkeypatch.setitem(sys.modules, "ray", SimpleNamespace(get=lambda value: value))
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(
        AutoTokenizer=SimpleNamespace(from_pretrained=lambda *args, **kwargs: SimpleNamespace(pad_token_id=0)),
    ))
    monkeypatch.setitem(sys.modules, "openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_converter",
                        SimpleNamespace(VerlDataProtoConverter=_Converter))
    store = InMemoryTrajectoryStore()
    await _save_samples(store, 2)
    runner = TrainingRunner(
        redis=InMemoryRedis(), trajectory_store=store, ppo=executor, activator=_FakeActivator(),
        model_id="model-1", base_model_path="/isolated/model", min_samples_for_training=2,
        max_samples_per_run=2, tmp_root=str(tmp_path),
    )
    started = await runner.start()
    run_id = started.run.training_run_id
    assert await asyncio.to_thread(entered.wait, 2)
    if cancel_mode == "stop":
        stopping = asyncio.create_task(runner.stop(run_id))
    else:
        runner._tasks[run_id].cancel()
        stopping = runner._tasks[run_id]
    try:
        for _ in range(100):
            if executor._cancel_requested:
                break
            await asyncio.sleep(0.001)
        assert executor._cancel_requested
    finally:
        release.set()
        await asyncio.wait_for(stopping, timeout=3)
    result = await runner.wait(run_id)
    stats = await store.stats()
    assert result.status == RunStatus.CANCELED
    if gate == "publish":
        assert len(repo.versions) == 1
        assert result.stage == RunStage.ACTIVATING
        assert result.lora_name == "model-1:v1"
        assert stats["trained_samples"] == 2
        assert stats["pending_samples"] == 0
    else:
        assert repo.versions == []
        assert executor._ppo_runner is None
        assert stats["trained_samples"] == 0
        assert stats["pending_samples"] == 2
        next_run = await runner.start()
        assert next_run.run.sample_ids == started.run.sample_ids
        await runner.wait(next_run.run.training_run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_stage", ["worker", "close"])
async def test_public_stop_is_bounded_and_keeps_live_worker_ownership(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    blocked_stage: str,
) -> None:
    """Timeout returns an active Run; only worker exit releases the sample claim."""
    from openjiuwen.agent_evolving.agent_rl.online import training_runner as runner_module
    from openjiuwen.agent_evolving.agent_rl.online.backends.rl import trainer as trainer_module

    monkeypatch.setattr(trainer_module, "CANCEL_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(runner_module, "STOP_WAIT_SECONDS", 0.03)
    entered = threading.Event()
    release = threading.Event()
    repo = _Repository("none", entered, release)
    executor = PPOTrainingExecutor(
        base_model_path="/isolated/model", lora_repo=repo, nproc_per_node=1,
        training_gpu_ids="", ppo_config_path=None,
    )

    def worker(**kwargs: object) -> None:
        entered.set()
        assert release.wait(5)
        executor._raise_if_cancelled("blocked worker")

    def close() -> None:
        if blocked_stage == "close":
            assert release.wait(5)

    monkeypatch.setattr(executor, "_run_ppo_training_sync", worker)
    monkeypatch.setattr(executor, "close", close)
    store = InMemoryTrajectoryStore()
    await _save_samples(store, 2)
    runner = TrainingRunner(
        redis=InMemoryRedis(), trajectory_store=store, ppo=executor, activator=_FakeActivator(),
        model_id="model-1", base_model_path="/isolated/model", min_samples_for_training=2,
        max_samples_per_run=2, tmp_root=str(tmp_path),
    )
    started = await runner.start()
    run_id = started.run.training_run_id
    assert await asyncio.to_thread(entered.wait, 2)
    try:
        stopped = await asyncio.wait_for(runner.stop(run_id), timeout=0.2)
        assert stopped.status == RunStatus.RUNNING
        assert not runner._tasks[run_id].done()
        assert executor._active_training_task is not None
        assert (await store.stats())["pending_samples"] == 0
        repeated = await asyncio.wait_for(runner.stop(run_id), timeout=0.2)
        assert repeated.status == RunStatus.RUNNING
        duplicate = await runner.start()
        assert duplicate.run.training_run_id == run_id
        assert repo.versions == []
    finally:
        release.set()
        result = await asyncio.wait_for(runner.wait(run_id), timeout=2)
    assert result.status == RunStatus.CANCELED
    assert (await store.stats())["pending_samples"] == 2
    assert executor._active_training_task is None
