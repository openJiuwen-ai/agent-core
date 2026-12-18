# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Training Run adapter for shared PPO batch execution."""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from pathlib import Path
from typing import Any, Optional

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error

from ...abstract.lora import LoRARepositoryProtocol, LoRAVersionLike
from ...core.training_process import release_accelerator_memory
from ...training_runner import TrainingArtifact
from ..plugins import EvalRequest, call_evaler
from .ppo_engine import PPOBatchEngine

logger = logging.getLogger("online_rl.backends.rl")

# How long cancel() waits for the worker thread before reporting that it did
# not stop. Long enough for a PPO step to reach its cancellation check, short
# enough that a stop request is not blocked for the whole training run.
CANCEL_WAIT_SECONDS = 30.0

_DEFAULT_TMP_ROOT = "/tmp/agent_rl_online"


class PPOTrainingExecutor(PPOBatchEngine):
    """Adapt PPO batch execution to the durable Training Run lifecycle."""

    def __init__(
        self,
        *,
        base_model_path: str,
        lora_repo: Optional[LoRARepositoryProtocol],
        notifier: Any | None = None,
        nproc_per_node: int,
        training_gpu_ids: str,
        ppo_config_path: Optional[str],
        ppo_samples_per_step: int = 0,
        evaler: Any | None = None,
    ) -> None:
        super().__init__(
            base_model_path=base_model_path,
            lora_repo=lora_repo,
            nproc_per_node=nproc_per_node,
            training_gpu_ids=training_gpu_ids,
            ppo_config_path=ppo_config_path,
            ppo_samples_per_step=ppo_samples_per_step,
        )
        self.notifier = notifier
        self.evaler = evaler
        self._active_training_run_id: str | None = None
        self._active_training_task: asyncio.Task[Optional[LoRAVersionLike]] | None = None
        self._cancel_requested = False
        self._health_error: Exception | None = None
        self._cancel_cleanup_task: asyncio.Task | None = None

    async def aclose(self) -> None:
        """Close the Ray-backed runner and the inference notifier."""

        if self.notifier is not None:
            try:
                await self.notifier.close()
            except Exception as exc:
                logger.debug("Failed to close inference notifier: %s", exc)
        self.close()

    def close(self) -> None:
        super().close()
        # The Ray actor owns the training GPU memory; this only cleans the
        # parent process's allocator cache, which the actor cannot touch.
        release_accelerator_memory()

    def request_stop(self) -> dict[str, object]:
        """Request stop for the current PPO actor and release accelerator memory."""

        had_runner = self._ppo_runner is not None
        if not self._request_cancel():
            self.close()
        return {"active": had_runner, "action": "ray.kill" if had_runner else "none", "name": "ppo"}

    async def cancel(self, training_run_id: str) -> bool:
        """Stop the active Ray actor and wait for its worker thread to exit.

        Returns True only when the worker actually stopped within
        ``CANCEL_WAIT_SECONDS``. Returning True is what tells the caller it can
        skip cancelling the task, so a True here while the thread keeps running
        would leave a CANCELED Run whose LoRA still gets published. When the
        thread or actor cleanup does not settle, return False and retain the
        Run and its sample ownership until background cleanup completes.
        """

        if training_run_id != self._active_training_run_id:
            return False
        publication_started = self._request_cancel()
        training_task = self._active_training_task
        if training_task is None or training_task.done():
            return True
        cleanup_task = self._ensure_cancel_cleanup(training_task, publication_started)
        # The task is being torn down on purpose, so its failure is expected;
        # log it rather than letting it vanish, because a cancellation that also
        # broke the actor is worth seeing.
        try:
            await asyncio.wait_for(asyncio.shield(cleanup_task), timeout=CANCEL_WAIT_SECONDS)
        except asyncio.TimeoutError:
            # The worker is still winding down (a long Ray step, or a stage
            # that has no cancellation check). Hand control back so the caller
            # can return the still-active Run without releasing its samples.
            logger.warning(
                "Training Run %s did not stop within %.0fs; retaining background cleanup ownership",
                training_run_id,
                CANCEL_WAIT_SECONDS,
            )
            return False
        except asyncio.CancelledError:
            logger.info("Training Run %s cancelled", training_run_id)
        except Exception:
            logger.warning(
                "Training Run %s failed while being cancelled",
                training_run_id,
                exc_info=True,
            )
        return True

    def _ensure_cancel_cleanup(self, training_task: asyncio.Task, publication_started: bool) -> asyncio.Task:
        """Keep one cleanup owner for both explicit and external cancellation."""
        if self._cancel_cleanup_task is None:
            async def cleanup() -> Optional[LoRAVersionLike]:
                if not publication_started:
                    await asyncio.to_thread(self.close)
                try:
                    return await asyncio.shield(training_task)
                finally:
                    if not publication_started:
                        # Startup can create an actor after the first close.
                        await asyncio.to_thread(self.close)

            self._cancel_cleanup_task = asyncio.create_task(cleanup())
        return self._cancel_cleanup_task

    def check_health(self) -> None:
        """Raise when the Ray scheduler or actor cannot continue."""

        if self._health_error is not None:
            raise build_error(
                StatusCode.AGENT_RL_PPO_SCHEDULER_RUNTIME_ERROR,
                cause=self._health_error,
                error_msg="online PPO scheduler failed",
            ) from self._health_error

    async def train_batch(
        self,
        *,
        user_id: str,
        samples: list[dict[str, Any]],
        training_count: int,
        tmp_root: str,
        init_lora_name: str | None = None,
        init_lora_path: str | None = None,
    ) -> Optional[str]:
        """Train and publish one immutable sample batch."""

        run_dir = Path(tmp_root) / f"run_{training_count}_{uuid.uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            if not samples:
                raise build_error(
                    StatusCode.AGENT_RL_TRAINING_SAMPLES_INVALID,
                    error_msg="PPO training requires at least one sample",
                )
            if init_lora_name is None:
                (
                    init_lora_adapter_path,
                    training_source,
                    parent_lora_id,
                    parent_lora_version,
                ) = self._resolve_init_lora_adapter_path(user_id)
            else:
                init_lora_adapter_path = str(init_lora_path or "")
                training_source = "base_model" if init_lora_name == "base" else "active_lora"
                parent_lora_id = "" if init_lora_name == "base" else init_lora_name
                parent_lora_version = "" if init_lora_name == "base" else init_lora_name.rsplit(":", 1)[-1]
            training_task = asyncio.create_task(
                asyncio.to_thread(
                    self._run_ppo_training_sync,
                    user_id=user_id,
                    samples=samples,
                    run_dir=run_dir,
                    init_lora_adapter_path=init_lora_adapter_path,
                    training_source=training_source,
                    parent_lora_id=parent_lora_id,
                    parent_lora_version=parent_lora_version,
                )
            )
            self._active_training_task = training_task
            version = await asyncio.shield(training_task)
            if version is not None:
                version = await self._maybe_eval_lora(
                    user_id=user_id,
                    samples=samples,
                    training_count=training_count,
                    version=version,
                )
            published_path = version.path if version is not None else None
            if self.notifier is not None and published_path:
                try:
                    await self.notifier.notify_update(user_id, published_path)
                except Exception:
                    logger.warning("Failed to notify vLLM for LoRA hot-load (non-fatal)")
            return published_path
        except asyncio.CancelledError:
            # All cancellation entrances must close the same publication gate.
            publication_started = self._request_cancel()
            task = self._active_training_task
            if task is not None:
                try:
                    cleanup_task = self._ensure_cancel_cleanup(task, publication_started)
                    while True:
                        try:
                            version = await asyncio.shield(cleanup_task)
                            break
                        except asyncio.CancelledError:
                            if cleanup_task.done():
                                raise
                            # Repeated outer cancellation cannot release a live worker.
                except asyncio.CancelledError:
                    logger.info("PPO batch %s cancelled during training", run_dir.name)
                except Exception:
                    logger.warning("PPO batch %s failed during cancellation", run_dir.name, exc_info=True)
                else:
                    # Publication has crossed its commit point. Return its actual
                    # artifact so the runner consumes the sample snapshot once.
                    if publication_started and version is not None:
                        return version.path
            raise
        except Exception as exc:
            if not self._cancel_requested and self._is_scheduler_failure(exc):
                self._health_error = exc
            await asyncio.to_thread(self.close)
            if isinstance(exc, BaseError):
                raise
            raise build_error(
                StatusCode.AGENT_RL_PPO_EXECUTION_ERROR,
                cause=exc,
                error_msg=str(exc),
            ) from exc
        finally:
            # Clear unconditionally: a task left behind by an early exit would
            # keep the next Run's cancel() from finding its own task.
            self._active_training_task = None
            self._cancel_cleanup_task = None
            shutil.rmtree(str(run_dir / "fsdp_ckpt"), ignore_errors=True)

    async def train(self, **kwargs: Any) -> TrainingArtifact:
        """Return the repository-assigned artifact for one Training Run."""

        if self.lora_repo is None:
            raise build_error(
                StatusCode.AGENT_RL_PPO_EXECUTION_ERROR,
                error_msg="online PPO requires a LoRA repository",
            )
        model_id = str(kwargs["model_id"])
        training_run_id = str(kwargs["training_run_id"])
        if self._active_training_run_id is not None:
            raise build_error(
                StatusCode.AGENT_RL_PPO_EXECUTION_ERROR,
                error_msg="a PPO Run still owns the executor",
            )
        self._active_training_run_id = training_run_id
        self._publish_started = False
        self._cancel_requested = False
        try:
            versions_before = len(self.lora_repo.list_versions(model_id))
            path = await self.train_batch(
                user_id=model_id,
                samples=kwargs["samples"],
                training_count=versions_before + 1,
                tmp_root=str(kwargs.get("tmp_root") or _DEFAULT_TMP_ROOT),
                init_lora_name=str(kwargs.get("init_lora_name") or "base"),
                init_lora_path=str(kwargs.get("init_lora_path") or ""),
            )
            latest = self.lora_repo.get_latest(model_id)
            if latest is None or path is None:
                raise build_error(
                    StatusCode.AGENT_RL_PPO_EXECUTION_ERROR,
                    error_msg="PPO completed without a published LoRA artifact",
                )
            return TrainingArtifact(lora_name=f"{model_id}:{latest.version}", lora_path=path)
        finally:
            if self._active_training_run_id == training_run_id:
                self._active_training_run_id = None
                self._cancel_requested = False

    async def _maybe_eval_lora(
        self,
        *,
        user_id: str,
        samples: list[dict[str, Any]],
        training_count: int,
        version: LoRAVersionLike,
    ) -> LoRAVersionLike:
        """Apply the configured evaler to a freshly published LoRA."""

        if self.evaler is None or self.lora_repo is None:
            return version

        request = EvalRequest(
            user_id=user_id,
            lora_id=f"{user_id}:{version.version}",
            lora_version=version.version,
            lora_path=version.path,
            base_model_path=self.base_model_path,
            samples=samples,
            training_count=training_count,
            metadata={
                "trajectory_count": version.trajectory_count,
                "reward_avg": version.reward_avg,
            },
        )
        try:
            result = await call_evaler(self.evaler, request)
        except Exception as exc:
            logger.exception("Evaler failed for LoRA user=%s version=%s", user_id, version.version)
            return self.lora_repo.set_availability(
                user_id,
                version.version,
                available=False,
                reason=f"evaler exception: {exc}",
            )

        reason = result.reason or (
            f"score={result.score} target={result.target_score}"
            if result.score is not None or result.target_score is not None
            else "eval passed"
        )
        evaluated = self.lora_repo.set_availability(
            user_id,
            version.version,
            available=result.passed,
            reason=reason,
        )
        logger.info(
            "Evaler completed for LoRA user=%s version=%s passed=%s score=%s target=%s reason=%s metrics=%s",
            user_id,
            version.version,
            result.passed,
            result.score,
            result.target_score,
            result.reason,
            result.metrics,
        )
        return evaluated

    @staticmethod
    def _is_scheduler_failure(exc: Exception) -> bool:
        try:
            from ray.exceptions import RayActorError, RaySystemError
        except ImportError:
            return False
        return isinstance(exc, (RayActorError, RaySystemError))


__all__ = ["PPOTrainingExecutor"]
