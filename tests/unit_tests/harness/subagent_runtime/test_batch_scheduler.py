# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for BatchSubagentScheduler and parent-child slot borrowing."""

from __future__ import annotations

import asyncio

import pytest

from openjiuwen.harness.subagent_runtime import (
    BATCH_GROUP_FINISHED_EVENT_TYPE,
    BATCH_GROUP_STARTED_EVENT_TYPE,
    BatchGroupEvent,
    BatchLineage,
    BatchSubagentScheduler,
    BatchTaskSpec,
    BorrowableSlotPool,
    batch_lineage_scope,
    current_batch_lineage,
)


class TestBorrowableSlotPool:
    """Verify non-blocking extra reservation and strict capacity bounds."""

    @pytest.mark.asyncio
    async def test_try_acquire_and_release_bounds(self) -> None:
        pool = BorrowableSlotPool(3)
        assert pool.capacity == 3
        assert pool.available == 3

        granted = await pool.try_acquire_up_to(2)
        assert granted == 2
        assert pool.available == 1

        extra = await pool.try_acquire_up_to(5)
        assert extra == 1
        assert pool.available == 0

        none_left = await pool.try_acquire_up_to(1)
        assert none_left == 0

        await pool.release(3)
        assert pool.available == 3

        with pytest.raises(ValueError, match="capacity"):
            await pool.release(1)


class TestBatchSubagentScheduler:
    """Verify root concurrency cap, deadlock-free nested borrowing, and depth guard."""

    @pytest.mark.asyncio
    async def test_root_fan_out_respects_max_concurrency_and_preserves_order(self) -> None:
        events: list[BatchGroupEvent] = []
        scheduler = BatchSubagentScheduler(
            max_concurrency=2,
            max_depth=3,
            event_listener=events.append,
        )
        active = 0
        peak_active = 0

        async def executor(spec: BatchTaskSpec, lineage: BatchLineage) -> str:
            nonlocal active, peak_active
            assert current_batch_lineage() == lineage
            active += 1
            peak_active = max(peak_active, active)
            await asyncio.sleep(0.02 if spec.task_id == "t1" else 0.005)
            active -= 1
            return f"done:{spec.task_id}:d{lineage.depth}"

        specs = [BatchTaskSpec(task_id=f"t{i}", query=f"q{i}") for i in (1, 2, 3, 4)]
        result = await scheduler.execute_batch(specs, executor)

        assert result.status == "completed"
        assert peak_active <= 2
        assert [item.task_id for item in result.tasks] == ["t1", "t2", "t3", "t4"]
        assert [item.output for item in result.tasks] == [
            "done:t1:d1",
            "done:t2:d1",
            "done:t3:d1",
            "done:t4:d1",
        ]
        assert [e.event_type for e in events] == [
            BATCH_GROUP_STARTED_EVENT_TYPE,
            BATCH_GROUP_FINISHED_EVENT_TYPE,
        ]
        assert events[-1].completed_count == 4
        assert scheduler.slot_pool.available == 2

    @pytest.mark.asyncio
    async def test_nested_fan_out_never_deadlocks_even_when_max_concurrency_is_one(self) -> None:
        scheduler = BatchSubagentScheduler(max_concurrency=1, max_depth=3)
        active_leaf_workers = 0
        peak_leaf_workers = 0

        async def executor(spec: BatchTaskSpec, lineage: BatchLineage) -> str:
            nonlocal active_leaf_workers, peak_leaf_workers
            if lineage.depth < 3:
                # Waiting parent holds its single slot while spawning 2 children!
                children = [
                    BatchTaskSpec(task_id=f"{spec.task_id}_c1", query="sub1"),
                    BatchTaskSpec(task_id=f"{spec.task_id}_c2", query="sub2"),
                ]
                sub_res = await scheduler.execute_batch(children, executor)
                assert sub_res.status == "completed"
                return "+".join(str(item.output) for item in sub_res.tasks)

            active_leaf_workers += 1
            peak_leaf_workers = max(peak_leaf_workers, active_leaf_workers)
            await asyncio.sleep(0.005)
            active_leaf_workers -= 1
            return spec.task_id

        root_tasks = [
            BatchTaskSpec(task_id="r1", query="root1"),
            BatchTaskSpec(task_id="r2", query="root2"),
        ]
        res = await asyncio.wait_for(scheduler.execute_batch(root_tasks, executor), timeout=3.0)

        assert res.status == "completed"
        assert peak_leaf_workers == 1
        assert res.tasks[0].output == "r1_c1_c1+r1_c1_c2+r1_c2_c1+r1_c2_c2"
        assert scheduler.slot_pool.available == 1

    @pytest.mark.asyncio
    async def test_nested_fan_out_opportunistically_borrows_extra_free_slots(self) -> None:
        scheduler = BatchSubagentScheduler(max_concurrency=3, max_depth=2)
        leaf_peak = 0
        leaf_active = 0

        async def executor(spec: BatchTaskSpec, lineage: BatchLineage) -> str:
            nonlocal leaf_active, leaf_peak
            if lineage.depth == 1:
                # 1 root parent holds 1 slot -> 2 free slots remain in pool.
                # Spawning 3 children should run across 1 borrowed + 2 reserved = 3 parallel lanes!
                children = [BatchTaskSpec(task_id=f"c{i}", query="child") for i in range(3)]
                child_res = await scheduler.execute_batch(children, executor)
                return str(len(child_res.tasks))

            leaf_active += 1
            leaf_peak = max(leaf_peak, leaf_active)
            await asyncio.sleep(0.03)
            leaf_active -= 1
            return spec.task_id

        res = await scheduler.execute_batch([BatchTaskSpec(task_id="root", query="go")], executor)
        assert res.status == "completed"
        assert leaf_peak == 3
        assert scheduler.slot_pool.available == 3

    @pytest.mark.asyncio
    async def test_max_depth_guard_and_per_task_error_isolation(self) -> None:
        scheduler = BatchSubagentScheduler(max_concurrency=2, max_depth=1)

        async def executor(spec: BatchTaskSpec, lineage: BatchLineage) -> str:
            if spec.task_id == "nested":
                nested_res = await scheduler.execute_batch(
                    [BatchTaskSpec(task_id="too_deep", query="x")],
                    executor,
                )
                assert nested_res.status == "error"
                assert "max depth exceeded" in nested_res.summary
                return nested_res.summary
            if spec.task_id == "boom":
                raise RuntimeError("tool timeout")
            return "ok"

        res = await scheduler.execute_batch(
            [
                BatchTaskSpec(task_id="nested", query="q1"),
                BatchTaskSpec(task_id="boom", query="q2"),
                BatchTaskSpec(task_id="good", query="q3"),
            ],
            executor,
        )
        assert res.status == "error"
        assert res.tasks[0].status == "completed"
        assert res.tasks[1].status == "error"
        assert res.tasks[1].error == "tool timeout"
        assert res.tasks[2].output == "ok"

    @pytest.mark.asyncio
    async def test_external_parent_lineage_or_stale_context_cannot_bypass_concurrency_cap(self) -> None:
        scheduler = BatchSubagentScheduler(max_concurrency=2, max_depth=3)
        active = 0
        peak_active = 0
        detached_tasks: list[asyncio.Task[None]] = []

        async def worker(spec: BatchTaskSpec, _lineage: BatchLineage) -> str:
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            await asyncio.sleep(0.025)
            active -= 1
            return spec.query

        forged_parent = BatchLineage(
            group_id="forged_group",
            depth=1,
            parent_subagent_id="sub_forged_parent",
            root_delegation_id="root_forged",
        )
        specs = [BatchTaskSpec(task_id=f"f{i}", query=f"q{i}") for i in range(4)]

        # 1. Explicit parent_lineage without holding an actual pool slot must still acquire root slots.
        res = await scheduler.execute_batch(specs, worker, parent_lineage=forged_parent)
        assert res.status == "completed"
        assert peak_active <= 2
        assert scheduler.slot_pool.available == 2

        # 2. Manual batch_lineage_scope without pool.slot() must not grant a borrowed lane either.
        peak_active = 0
        async with batch_lineage_scope(forged_parent):
            res2 = await scheduler.execute_batch(specs, worker)
        assert res2.status == "completed"
        assert peak_active <= 2

        # 3. A detached task outliving pool.slot() must observe an inactive lane lease.
        slot_exited = asyncio.Event()

        async def detached_probe() -> None:
            await slot_exited.wait()
            assert scheduler.slot_pool.current_active_lane() is None
            res3 = await scheduler.execute_batch(specs, worker)
            assert res3.status == "completed"

        async with scheduler.slot_pool.slot():
            assert scheduler.slot_pool.current_active_lane() is not None
            detached_tasks.append(asyncio.create_task(detached_probe()))
        slot_exited.set()
        peak_active = 0
        await asyncio.gather(*detached_tasks)
        assert peak_active <= 2
        assert scheduler.slot_pool.available == 2

    @pytest.mark.asyncio
    async def test_duplicate_task_ids_preserve_every_outcome_in_input_order(self) -> None:
        scheduler = BatchSubagentScheduler(max_concurrency=2, max_depth=2)

        async def executor(spec: BatchTaskSpec, _lineage: BatchLineage) -> str:
            if spec.query == "bad":
                raise ValueError("bad query")
            return f"out:{spec.query}"

        specs = [
            BatchTaskSpec(task_id="dup", query="first"),
            BatchTaskSpec(task_id="dup", query="bad"),
            BatchTaskSpec(task_id="dup", query="third"),
        ]
        res = await scheduler.execute_batch(specs, executor)
        assert res.status == "error"
        assert len(res.tasks) == 3
        assert [t.status for t in res.tasks] == ["completed", "error", "completed"]
        assert res.tasks[0].output == "out:first"
        assert res.tasks[1].error == "bad query"
        assert res.tasks[2].output == "out:third"

    @pytest.mark.asyncio
    async def test_cancellation_reclaims_slots_and_preserves_cancelled_error(self) -> None:
        events: list[BatchGroupEvent] = []

        def flaky_listener(event: BatchGroupEvent) -> None:
            events.append(event)
            if event.status == "cancelled":
                raise RuntimeError("listener failure must not swallow CancelledError")

        scheduler = BatchSubagentScheduler(
            max_concurrency=3,
            max_depth=2,
            event_listener=flaky_listener,
        )
        nested_started = asyncio.Event()

        async def executor(spec: BatchTaskSpec, lineage: BatchLineage) -> str:
            if lineage.depth == 1:
                children = [BatchTaskSpec(task_id=f"c{i}", query="child") for i in range(3)]
                await scheduler.execute_batch(children, executor)
                return "root_done"
            nested_started.set()
            await asyncio.sleep(5.0)
            return spec.task_id

        batch_task = asyncio.create_task(scheduler.execute_batch([BatchTaskSpec(task_id="root", query="go")], executor))
        await asyncio.wait_for(nested_started.wait(), timeout=2.0)
        assert scheduler.slot_pool.available == 0

        batch_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await batch_task

        assert scheduler.slot_pool.available == 3
        assert any(e.status == "cancelled" for e in events)

        # Pool remains fully usable after cancellation recovery.
        follow_up = await scheduler.execute_batch(
            [BatchTaskSpec(task_id="after", query="ok")],
            lambda s, _l: asyncio.sleep(0, result=s.query),
        )
        assert follow_up.status == "completed"
        assert scheduler.slot_pool.available == 3
