# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared Ray/VERL execution engine for PPO training adapters."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

from ....storage.lora_repo import LoRAPublishRequest, LoRARepository
from ...abstract.lora import LoRARepositoryProtocol, LoRAVersionLike

logger = logging.getLogger("online_rl.backends.rl")


class PPOBatchEngine:
    """Initialize PPO infrastructure, train one batch, and publish its LoRA."""

    def __init__(
        self,
        *,
        base_model_path: str,
        lora_repo: Optional[LoRARepositoryProtocol | LoRARepository],
        nproc_per_node: int,
        training_gpu_ids: str,
        ppo_config_path: Optional[str],
        ppo_samples_per_step: int = 0,
    ) -> None:
        self.base_model_path = base_model_path
        self.lora_repo = lora_repo
        self.nproc_per_node = nproc_per_node
        self.training_gpu_ids = training_gpu_ids
        self.ppo_config_path = ppo_config_path
        self.ppo_samples_per_step = max(0, int(ppo_samples_per_step))
        self._ppo_runner: Any = None
        self._ppo_initialized = False
        self._ppo_config = None
        self._ppo_init_lora_adapter_path = ""
        self._publication_lock = threading.Lock()
        self._publish_started = False
        self._cancel_requested = False

    def _request_cancel(self) -> bool:
        """Record cancellation atomically with admission to irreversible publication."""
        with self._publication_lock:
            self._cancel_requested = True
            return self._publish_started

    def _begin_publication(self) -> None:
        """Admit publication only if cancellation has not already won the gate."""
        with self._publication_lock:
            self._raise_if_cancelled("LoRA publication")
            self._publish_started = True

    def close(self) -> None:
        """Stop the current Ray actor when one exists."""

        if self._ppo_runner is not None:
            try:
                import ray

                ray.kill(self._ppo_runner, no_restart=True)
            except Exception as exc:
                logger.debug("Failed to kill PPO runner (may already be dead): %s", exc)
        self._ppo_runner = None
        self._ppo_initialized = False
        self._ppo_init_lora_adapter_path = ""

    def _resolve_init_lora_adapter_path(self, user_id: str) -> tuple[str, str, str, str]:
        if self.lora_repo is None:
            return "", "base_model", "", ""
        latest_available = self.lora_repo.get_latest_available(user_id)
        if latest_available is None:
            latest_any = self.lora_repo.get_latest(user_id)
            if latest_any is not None:
                logger.info(
                    "No available LoRA found for user=%s, falling back to base model; latest=%s status=%s",
                    user_id,
                    latest_any.version,
                    latest_any.availability_status,
                )
            return "", "base_model", "", ""
        logger.info(
            "Using available LoRA as training init user=%s version=%s status=%s path=%s",
            user_id,
            latest_available.version,
            latest_available.availability_status,
            latest_available.path,
        )
        return (
            latest_available.path,
            f"lora:{latest_available.version}",
            f"{user_id}:{latest_available.version}",
            latest_available.version,
        )

    def _init_ppo_trainer(self, *, init_lora_adapter_path: str = "") -> None:
        if self._ppo_initialized and self._ppo_init_lora_adapter_path == init_lora_adapter_path:
            return
        if self._ppo_initialized:
            self.close()

        import ray

        from openjiuwen.agent_evolving.agent_rl.optimizer.task_runner import OnlineTaskRunner, get_ppo_ray_runtime_env

        from .ppo_config import compose_online_ppo_config

        if not ray.is_initialized():
            runtime_env = get_ppo_ray_runtime_env()
            if self.training_gpu_ids:
                visible_devices_env = os.getenv("ONLINE_RL_VISIBLE_DEVICES_ENV", "CUDA_VISIBLE_DEVICES")
                runtime_env.setdefault("env_vars", {})[visible_devices_env] = self.training_gpu_ids
            ray.init(runtime_env=runtime_env, namespace="OnlineRL")
            logger.info("Ray initialized for online PPO (GPUs=%s)", self.training_gpu_ids or "default")

        config = compose_online_ppo_config(
            model_path=self.base_model_path,
            n_gpus_per_node=self.nproc_per_node,
            config_path=self.ppo_config_path,
            init_lora_adapter_path=init_lora_adapter_path or None,
        )
        self._ppo_config = config
        runner_options = OnlineTaskRunner.options  # type: ignore[attr-defined]  # pylint: disable=no-member
        self._ppo_runner = runner_options(
            name="online_ppo_runner",
            lifetime="detached",
        ).remote()
        ray.get(self._ppo_runner.init_trainer.remote(config))
        self._ppo_initialized = True
        self._ppo_init_lora_adapter_path = init_lora_adapter_path
        logger.info("OnlineTaskRunner (PPO) initialized")

    def _run_ppo_training_sync(
        self,
        *,
        user_id: str,
        samples: list[dict[str, Any]],
        run_dir: Path,
        init_lora_adapter_path: str = "",
        training_source: str = "base_model",
        parent_lora_id: str = "",
        parent_lora_version: str = "",
    ) -> Optional[LoRAVersionLike]:
        """Convert samples, run PPO steps, and publish one immutable LoRA."""

        import ray

        from ....rl_trainer.verl_converter import VerlDataProtoConverter

        if not samples:
            raise ValueError("PPO training requires at least one sample")
        self._raise_if_cancelled("startup")
        self._init_ppo_trainer(init_lora_adapter_path=init_lora_adapter_path)
        # Ray may have taken seconds to come up; the actor exists now, but the
        # caller may already be gone.
        self._raise_if_cancelled("trainer init")

        pad_token_id = 0
        try:
            from transformers import AutoTokenizer

            tokenizer = AutoTokenizer.from_pretrained(self.base_model_path, trust_remote_code=True)
            pad_token_id = tokenizer.pad_token_id or 0
        except Exception:
            logger.debug("Could not load tokenizer for pad_token_id, using 0")

        data_cfg = getattr(self._ppo_config, "data", None)
        max_prompt_length = int(data_cfg.max_prompt_length) if data_cfg and data_cfg.get("max_prompt_length") else None
        max_response_length = (
            int(data_cfg.max_response_length) if data_cfg and data_cfg.get("max_response_length") else None
        )
        truncation = str(data_cfg.get("truncation", "truncate")) if data_cfg else "truncate"
        filter_overlong_prompts = bool(data_cfg.get("filter_overlong_prompts", False)) if data_cfg else False
        raw_prompt_max = max(
            (len((sample.get("trajectory") or {}).get("prompt_ids") or []) for sample in samples), default=0
        )
        raw_response_max = max(
            (len((sample.get("trajectory") or {}).get("response_ids") or []) for sample in samples), default=0
        )
        logger.info(
            "Preparing DataProto: raw_prompt_max=%d raw_response_max=%d "
            "cfg_prompt_max=%s cfg_response_max=%s truncation=%s filter_overlong_prompts=%s",
            raw_prompt_max,
            raw_response_max,
            max_prompt_length,
            max_response_length,
            truncation,
            filter_overlong_prompts,
        )

        converter = VerlDataProtoConverter(
            pad_token_id=pad_token_id,
            max_prompt_length=max_prompt_length,
            max_response_length=max_response_length,
            truncation=truncation,
            filter_overlong_prompts=filter_overlong_prompts,
        )
        chunks = self._sample_chunks(samples)
        step_metrics: list[dict[str, float | int]] = []
        logger.info(
            "PPO run user=%s total_samples=%d ppo_steps=%d samples_per_step=%s",
            user_id,
            len(samples),
            len(chunks),
            self.ppo_samples_per_step or "all",
        )
        for step_index, chunk in enumerate(chunks, start=1):
            self._raise_if_cancelled(f"PPO step {step_index}/{len(chunks)}")
            data_proto = converter.convert_samples(chunk)
            logger.info(
                "Converted PPO chunk %d/%d: samples=%d batch_size=%d prompt_width=%d "
                "response_width=%d dropped=%s prompt_truncated=%s response_truncated=%s",
                step_index,
                len(chunks),
                len(chunk),
                len(data_proto),
                int(data_proto.batch["prompts"].shape[-1]),
                int(data_proto.batch["responses"].shape[-1]),
                data_proto.meta_info.get("dropped_samples"),
                data_proto.meta_info.get("prompt_truncated_samples"),
                data_proto.meta_info.get("response_truncated_samples"),
            )
            try:
                metrics = ray.get(self._ppo_runner.train_on_batch.remote(data_proto))
            except Exception:
                logger.exception("PPO train_step %d/%d failed", step_index, len(chunks))
                raise
            numeric_metrics = {key: value for key, value in metrics.items() if isinstance(value, (int, float))}
            step_metrics.append(numeric_metrics)
            logger.info("PPO train_step %d/%d metrics: %s", step_index, len(chunks), numeric_metrics)

        # Do not publish an artifact for a Run the caller already cancelled;
        # the samples have been restored to the queue.
        self._raise_if_cancelled("LoRA export")
        peft_dir = ray.get(self._ppo_runner.export_lora.remote(str(run_dir), self.base_model_path))
        if self.lora_repo is None:
            return None
        scores = [sample.get("judge", {}).get("score", 0.0) for sample in samples]
        avg_score = sum(scores) / len(scores) if scores else 0.0
        self._begin_publication()
        version = self.lora_repo.publish(
            LoRAPublishRequest(
                user_id=user_id,
                lora_path=peft_dir,
                metadata={
                    "sample_count": len(samples),
                    "avg_score": avg_score,
                    "training_mode": "ppo",
                    "ppo_steps": len(chunks),
                    "ppo_samples_per_step": self.ppo_samples_per_step or len(samples),
                    "ppo_metrics": step_metrics[-1] if step_metrics else {},
                    "ppo_step_metrics": step_metrics,
                    "training_source": training_source,
                },
                base_model=self.base_model_path,
                parent_lora_id=parent_lora_id,
                parent_lora_version=parent_lora_version,
                parent_lora_path=init_lora_adapter_path,
                availability_status="pending",
                training_source=training_source,
            )
        )
        logger.info("Published PPO LoRA user=%s version=%s avg_score=%.3f", user_id, version.version, avg_score)
        return version

    def _raise_if_cancelled(self, stage: str) -> None:
        """Abort the worker thread when cancel() was called meanwhile.

        ``cancel()`` can only kill a Ray actor that already exists. While the
        thread is still starting Ray or composing the config there is nothing to
        kill, so the thread has to notice the request itself; otherwise it runs
        the whole PPO job, publishes a LoRA, and cancel() only returns once the
        work it was supposed to stop has finished.
        """

        if getattr(self, "_cancel_requested", False):
            raise asyncio.CancelledError(f"PPO training cancelled during {stage}")

    def _sample_chunks(self, samples: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        if self.ppo_samples_per_step <= 0 or self.ppo_samples_per_step >= len(samples):
            return [samples]
        chunks = []
        for offset in range(0, len(samples), self.ppo_samples_per_step):
            end = offset + self.ppo_samples_per_step
            chunks.append(samples[offset:end])
        return chunks


__all__ = ["PPOBatchEngine"]
