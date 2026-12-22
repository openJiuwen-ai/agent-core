# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SilentTaskRunner: background task host with observation suppression and per-module aclose."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import uuid
from typing import Any, Awaitable, Callable

from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.call_scope import LlmObservationSuppression
from openjiuwen.harness.rails.evolution.manager.types import DispatchReceipt


class SilentTaskRunner:
    """Host background silent-execution and maintenance tasks for EvolutionManager.

    Provides:
    - Per-module and global concurrency semaphores;
    - Automatic ``LlmObservationSuppression`` + ``TrajectorySpanProcessor.suppress()``
      so background LLM calls never pollute main-session traces or streaming UI;
    - Isolated per-module draining/cancellation during hot unregister or shutdown.
    """

    def __init__(
        self,
        *,
        trajectory_span_processor: TrajectorySpanProcessor | None = None,
        global_max_concurrent: int = 2,
        default_timeout: float = 300.0,
        max_pending_per_module: int = 64,
    ) -> None:
        if global_max_concurrent < 1:
            raise ValueError("global_max_concurrent must be >= 1")
        if max_pending_per_module < 1:
            raise ValueError("max_pending_per_module must be >= 1")
        self._trajectory_span_processor = trajectory_span_processor
        self._global_max_concurrent = global_max_concurrent
        self._default_timeout = default_timeout
        self._max_pending_per_module = int(max_pending_per_module)
        self._global_sem: asyncio.Semaphore | None = None
        self._global_sem_loop: asyncio.AbstractEventLoop | None = None
        self._module_limits: dict[str, int] = {}
        self._module_sems: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}
        self._tasks_by_module: dict[str, set[asyncio.Task[Any]]] = {}
        self._closing_modules: set[str] = set()
        self._closed_all: bool = False

    def configure_module_limit(self, module_id: str, max_concurrent: int) -> None:
        """Set or update the per-module concurrency limit without breaking in-flight semaphores."""
        limit = max(1, int(max_concurrent))
        previous = self._module_limits.get(module_id)
        self._module_limits[module_id] = limit
        if previous != limit and self.active_task_count(module_id) == 0:
            self._module_sems.pop(module_id, None)

    def reopen_module(self, module_id: str) -> None:
        """Allow submissions for a module that is being (re-)registered."""
        self._closing_modules.discard(module_id)

    def is_module_closing(self, module_id: str) -> bool:
        """Return True when the module or runner is draining/closed."""
        return self._closed_all or module_id in self._closing_modules

    def active_task_count(self, module_id: str | None = None) -> int:
        """Return the number of active background tasks globally or for one module."""
        if module_id is not None:
            tasks = self._tasks_by_module.get(module_id, set())
            return sum(1 for task in tasks if not task.done())
        count = 0
        for tasks in self._tasks_by_module.values():
            for task in tasks:
                if not task.done():
                    count += 1
        return count

    def submit(
        self,
        module_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        timeout: float | None = None,
        suppress_observation: bool = True,
        task_label: str = "silent",
    ) -> DispatchReceipt:
        """Schedule a background coroutine for a module and return synchronously."""
        task_id = f"evo_{module_id}_{uuid.uuid4().hex[:10]}"
        if self.is_module_closing(module_id):
            return DispatchReceipt(
                accepted=False,
                task_id=task_id,
                module_id=module_id,
                status="rejected_closing",
                reason="module or evolution manager is closing",
            )
        if self.active_task_count(module_id) >= self._max_pending_per_module:
            logger.warning(
                "[SilentTaskRunner] rejecting task for module=%s: pending queue limit (%d) reached",
                module_id,
                self._max_pending_per_module,
            )
            return DispatchReceipt(
                accepted=False,
                task_id=task_id,
                module_id=module_id,
                status="rejected_queue_full",
                reason=f"pending queue limit ({self._max_pending_per_module}) reached",
            )

        effective_timeout = self._default_timeout if timeout is None else timeout
        task = asyncio.create_task(
            self._run_guarded(
                module_id=module_id,
                task_id=task_id,
                coro_factory=coro_factory,
                timeout=effective_timeout,
                suppress_observation=suppress_observation,
            ),
            name=f"evolution-{module_id}-{task_label}-{task_id}",
        )
        bucket = self._tasks_by_module.setdefault(module_id, set())
        bucket.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            module_bucket = self._tasks_by_module.get(module_id)
            if module_bucket is not None:
                module_bucket.discard(done_task)
                if not module_bucket:
                    self._tasks_by_module.pop(module_id, None)

        task.add_done_callback(_on_done)
        return DispatchReceipt(
            accepted=True,
            task_id=task_id,
            module_id=module_id,
            status="accepted",
        )

    async def aclose_module(
        self,
        module_id: str,
        *,
        timeout: float = 30.0,
        grace_timeout: float = 5.0,
    ) -> None:
        """Drain then cancel active tasks belonging strictly to ``module_id``."""
        self._closing_modules.add(module_id)
        pending = [t for t in list(self._tasks_by_module.get(module_id, ())) if not t.done()]
        if not pending:
            self._tasks_by_module.pop(module_id, None)
            self._module_sems.pop(module_id, None)
            return

        done, still_running = await asyncio.wait(pending, timeout=timeout)
        del done
        if still_running:
            logger.warning(
                "[SilentTaskRunner] module=%s still has %d task(s) after %.1fs drain timeout; cancelling",
                module_id,
                len(still_running),
                timeout,
            )
            for task in still_running:
                task.cancel()
            _, stubborn = await asyncio.wait(still_running, timeout=grace_timeout)
            if stubborn:
                self._tasks_by_module[module_id] = set(stubborn)
                logger.warning(
                    "[SilentTaskRunner] module=%s still has %d task(s) after %.1fs cancel grace; retaining handles",
                    module_id,
                    len(stubborn),
                    grace_timeout,
                )
                raise TimeoutError(
                    f"SilentTaskRunner module={module_id} has {len(stubborn)} unfinished task(s) after cancel grace"
                )
        self._tasks_by_module.pop(module_id, None)
        self._module_sems.pop(module_id, None)

    async def aclose_all(
        self,
        *,
        timeout: float = 30.0,
        grace_timeout: float = 5.0,
    ) -> None:
        """Drain then cancel all active background tasks across all modules."""
        self._closed_all = True
        module_ids = list(self._tasks_by_module.keys())
        pending: list[asyncio.Task[Any]] = []
        for module_id in module_ids:
            for task in list(self._tasks_by_module.get(module_id, ())):
                if not task.done():
                    pending.append(task)
        if not pending:
            self._tasks_by_module.clear()
            self._module_sems.clear()
            return

        _, still_running = await asyncio.wait(pending, timeout=timeout)
        if still_running:
            logger.warning(
                "[SilentTaskRunner] %d background task(s) still running after %.1fs drain timeout; cancelling",
                len(still_running),
                timeout,
            )
            for task in still_running:
                task.cancel()
            _, stubborn = await asyncio.wait(still_running, timeout=grace_timeout)
            if stubborn:
                retained: dict[str, set[asyncio.Task[Any]]] = {}
                for mid, bucket in self._tasks_by_module.items():
                    alive = {t for t in bucket if t in stubborn and not t.done()}
                    if alive:
                        retained[mid] = alive
                self._tasks_by_module = retained
                logger.warning(
                    "[SilentTaskRunner] %d background task(s) still running after %.1fs cancel grace; "
                    "retaining handles",
                    len(stubborn),
                    grace_timeout,
                )
                raise TimeoutError(
                    f"SilentTaskRunner still has {len(stubborn)} unfinished task(s) after cancel grace"
                )
        self._tasks_by_module.clear()
        self._module_sems.clear()

    def _get_global_sem(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._global_sem is None or self._global_sem_loop is not loop:
            self._global_sem = asyncio.Semaphore(self._global_max_concurrent)
            self._global_sem_loop = loop
        return self._global_sem

    def _get_module_sem(self, module_id: str) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        cached = self._module_sems.get(module_id)
        if cached is not None and cached[0] is loop:
            return cached[1]
        limit = self._module_limits.get(module_id, 1)
        sem = asyncio.Semaphore(limit)
        self._module_sems[module_id] = (loop, sem)
        return sem

    async def _run_guarded(
        self,
        *,
        module_id: str,
        task_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
        timeout: float | None,
        suppress_observation: bool,
    ) -> None:
        global_sem = self._get_global_sem()
        module_sem = self._get_module_sem(module_id)
        obs_ctx = LlmObservationSuppression() if suppress_observation else nullcontext()
        traj_ctx = (
            self._trajectory_span_processor.suppress()
            if suppress_observation and self._trajectory_span_processor is not None
            else nullcontext()
        )
        try:
            with obs_ctx, traj_ctx:
                async with module_sem:
                    async with global_sem:
                        coro = coro_factory()
                        if timeout is not None and timeout > 0:
                            await asyncio.wait_for(coro, timeout=timeout)
                        else:
                            await coro
        except asyncio.CancelledError:
            logger.debug("[SilentTaskRunner] cancelled task=%s module=%s", task_id, module_id)
            raise
        except TimeoutError:
            logger.warning(
                "[SilentTaskRunner] task timed out: task=%s module=%s timeout=%s",
                task_id,
                module_id,
                timeout,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[SilentTaskRunner] task failed: task=%s module=%s error=%s",
                task_id,
                module_id,
                exc,
                exc_info=True,
            )


__all__ = ["SilentTaskRunner"]
