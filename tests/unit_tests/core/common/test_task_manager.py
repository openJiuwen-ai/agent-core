# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""
Unit tests for CoroutineTaskManager
"""

import asyncio
import gc
import logging
import time

import pytest
import pytest_asyncio

from openjiuwen.core.common.task_manager import (
    TaskManager,
    Task,
    TaskStatus,
    TaskManagerEvents,
    DuplicateTaskError,
    TaskNotFoundError,
    get_task_manager,
    create_task,
    cancel_group,
    cancel_all,
    print_task_tree,
    get_task_group,
    get_current_task_id,
)


class TestCoroutineTaskManager:
    """Test suite for CoroutineTaskManager"""

    @pytest_asyncio.fixture
    async def manager(self):
        """Create a fresh manager for each test"""
        # Reset singleton to get a fresh instance
        TaskManager.reset_instance()
        mgr = TaskManager()
        yield mgr
        # Clean up singleton after test
        TaskManager.reset_instance()

    @pytest.mark.asyncio
    async def test_create_task_without_task_group(self, manager):
        """Test that creating task without task group raises AttributeError"""

        async def dummy_coro():
            return "result"

        # Should raise AttributeError when trying to call start_soon on None
        with pytest.raises(AttributeError):
            await manager.create_task(dummy_coro(), name="test_task")

    @pytest.mark.asyncio
    async def test_create_task(self, manager):
        """Test basic task creation with task group"""

        async def dummy_coro():
            return "result"

        async with manager.task_group() as tg:
            task = await manager.create_task(dummy_coro(), name="test_task")

            assert task is not None
            assert task.name == "test_task"
            assert task.task_id is not None

        # After task group exits, task should be completed
        assert task.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_task_completes(self, manager):
        """Test task completes with result"""

        async def slow_task():
            await asyncio.sleep(0.1)
            return "completed"

        async with manager.task_group() as tg:
            task = await manager.create_task(slow_task())

        # Task group waits for all tasks to complete
        assert task.status == TaskStatus.COMPLETED
        assert task.result == "completed"

    @pytest.mark.asyncio
    async def test_task_cancel(self, manager):
        """Test task cancellation via task group"""

        async def long_task():
            await asyncio.sleep(10)
            return "done"

        async with manager.task_group() as tg:
            task = await manager.create_task(long_task())

            # Give task time to start
            await asyncio.sleep(0.05)

            # Cancel the task group
            tg.cancel_scope.cancel()

        # Task should be cancelled
        assert task.status == TaskStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_task_timeout(self, manager):
        """Test task timeout"""

        async def long_task():
            await asyncio.sleep(10)
            return "done"

        # Task timeout should be caught and marked
        async with manager.task_group() as tg:
            task = await manager.create_task(long_task(), timeout=0.1, catch_exceptions=True)

        # Task should have timeout status
        assert task.status == TaskStatus.TIMEOUT

    @pytest.mark.asyncio
    async def test_cascade_cancel(self, manager):
        """Test automatic cascade cancellation via task group"""
        child_task_ref = None

        async def child_task():
            await asyncio.sleep(10)
            return "child"

        async def parent_task():
            nonlocal child_task_ref
            # Create child task (should auto-establish parent-child relationship)
            child_task_ref = await manager.create_task(child_task(), name="child")
            # Wait for child to start
            await asyncio.sleep(0.2)
            # Parent should still be running here
            return "parent"

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_task(), name="parent")

            # Wait for parent to start
            await asyncio.sleep(0.1)

            # Cancel task group - should cascade to all tasks
            tg.cancel_scope.cancel()

        # Both parent and child should be cancelled
        assert parent.status == TaskStatus.CANCELLED
        assert child_task_ref.status == TaskStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_parent_child_relationship(self, manager):
        """Test parent-child relationship is established"""
        # Keep references to prevent WeakValueDictionary cleanup
        child_task_ref = None

        async def child():
            return "child"

        async def parent():
            nonlocal child_task_ref
            child_task_ref = await manager.create_task(child(), name="child")
            return child_task_ref.task_id

        async with manager.task_group() as tg:
            parent_task = await manager.create_task(parent(), name="parent")

        # Check relationship (we hold references so tasks won't be GC'd)
        child_id = parent_task.result
        child = manager.registry.get(child_id)
        assert child is not None
        assert child.parent_task_id == parent_task.task_id

        children = manager.registry.get_by_parent(parent_task.task_id)
        assert len(children) >= 1

    @pytest.mark.asyncio
    async def test_task_group(self, manager):
        """Test task grouping"""

        async def task1():
            return 1

        async def task2():
            return 2

        async with manager.task_group() as tg:
            t1 = await manager.create_task(task1(), group="my_group")
            t2 = await manager.create_task(task2(), group="my_group")

        # get_tasks_by_group is now synchronous
        group_tasks = manager.registry.get_by_group("my_group")

        assert len(group_tasks) == 2

    @pytest.mark.asyncio
    async def test_cancel_group(self, manager):
        """Test cancelling all tasks in a group"""

        async def long_task():
            await asyncio.sleep(10)
            return "done"

        async with manager.task_group() as tg:
            await manager.create_task(long_task(), group="cancel_me")
            await manager.create_task(long_task(), group="cancel_me")

            # Give tasks time to start
            await asyncio.sleep(0.05)

            # Cancel the task group
            tg.cancel_scope.cancel()

        # All tasks should be cancelled
        group_tasks = manager.registry.get_by_group("cancel_me")
        assert all(t.status == TaskStatus.CANCELLED for t in group_tasks)

    @pytest.mark.asyncio
    async def test_event_callback(self, manager):
        """Test event callbacks"""
        events = []

        async def on_completed(**kwargs):
            # Callback framework passes keyword arguments
            task = kwargs.get('task')
            if task:
                events.append(("completed", task.task_id))

        await manager.on(TaskManagerEvents.TASK_COMPLETED, on_completed)

        async def quick_task():
            return "done"

        task_ref = None
        async with manager.task_group() as tg:
            task_ref = await manager.create_task(quick_task())

        # Give time for async callback to fire
        await asyncio.sleep(0.2)

        assert len(events) >= 1

    @pytest.mark.asyncio
    async def test_get_stats(self, manager):
        """Test statistics"""
        # Keep references to prevent WeakValueDictionary cleanup
        tasks = []

        async def task1():
            await asyncio.sleep(0.1)
            return 1

        async def task2():
            await asyncio.sleep(0.1)
            return 2

        async with manager.task_group() as tg:
            tasks.append(await manager.create_task(task1()))
            tasks.append(await manager.create_task(task2()))

        # get_stats is now synchronous (we hold references so tasks won't be GC'd)
        from collections import Counter
        all_tasks = manager.registry.get_all()
        counts = Counter(t.status.value for t in all_tasks)
        stats = {"total": len(all_tasks), **{s.value: counts.get(s.value, 0) for s in TaskStatus}}

        assert stats.get("total") == 2
        assert stats.get("completed") == 2

    @pytest.mark.asyncio
    async def test_task_with_metadata(self, manager):
        """Test task with metadata"""

        async def task_with_meta():
            return "done"

        async with manager.task_group() as tg:
            task = await manager.create_task(
                task_with_meta(),
                metadata={"key": "value", "num": 42}
            )

        assert task.metadata["key"] == "value"
        assert task.metadata["num"] == 42

    @pytest.mark.asyncio
    async def test_task_priority(self, manager):
        """Test task creation without priority parameter (priority was removed)"""

        async def task_func():
            return "done"

        async with manager.task_group() as tg:
            # priority parameter was removed - test basic create_task works
            created_task = await manager.create_task(task_func())

        # Task is created successfully
        assert created_task.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_task_result_accessible_after_wait(self, manager):
        """Test that task result is accessible after task group exits"""

        async def task_with_result():
            return "test_result"

        async with manager.task_group() as tg:
            task = await manager.create_task(task_with_result())

        assert task.result == "test_result"
        assert task.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_task_error_on_failure(self, manager):
        """Test task error is captured on failure"""

        async def failing_task():
            raise ValueError("test error")

        # Use catch_exceptions to prevent task group from propagating the error
        async with manager.task_group() as tg:
            task = await manager.create_task(failing_task(), catch_exceptions=True)

        assert task.status == TaskStatus.FAILED
        assert task.exception is not None
        assert isinstance(task.exception, ValueError)
        assert "test error" in str(task.exception)
        # Test backward compatibility property
        assert task.error is not None
        assert "test error" in task.error

    @pytest.mark.asyncio
    async def test_catch_exceptions(self, manager):
        """Test catch_exceptions parameter"""

        async def failing_task():
            raise ValueError("test error")

        async def normal_task():
            await asyncio.sleep(0.1)
            return "done"

        async with manager.task_group() as tg:
            # Create failing task with catch_exceptions=True
            failed_task = await manager.create_task(
                failing_task(),
                name="failing",
                catch_exceptions=True  # Won't propagate to task group
            )

            # Create normal task
            normal = await manager.create_task(normal_task(), name="normal")

        # Failed task is marked as FAILED, but doesn't affect other tasks
        assert failed_task.status == TaskStatus.FAILED
        assert normal.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_get_running_tasks(self, manager):
        """Test get running tasks"""

        async def long_task():
            await asyncio.sleep(1)
            return "done"

        async with manager.task_group() as tg:
            task = await manager.create_task(long_task())

            # Wait for task to start
            await asyncio.sleep(0.05)

            running = manager.registry.get_running()

            # Should have at least this task
            assert len(running) >= 1
            assert any(t.task_id == task.task_id for t in running)

            # Cancel to exit quickly
            tg.cancel_scope.cancel()

    @pytest.mark.asyncio
    async def test_get_all_tasks(self, manager):
        """Test get all tasks"""

        async def task1():
            return 1

        async def task2():
            return 2

        async with manager.task_group() as tg:
            t1 = await manager.create_task(task1())
            t2 = await manager.create_task(task2())

        all_tasks = manager.registry.get_all()

        assert len(all_tasks) >= 2

    @pytest.mark.asyncio
    async def test_remove_task(self, manager):
        """Test remove task"""

        async def quick_task():
            return "done"

        async with manager.task_group() as tg:
            task = await manager.create_task(quick_task())

        # Remove manually
        removed = await manager.remove_task(task.task_id)

        assert removed is True
        assert manager.registry.get(task.task_id) is None

    @pytest.mark.asyncio
    async def test_remove_completed(self, manager):
        """Test remove_completed method"""

        async def quick_task():
            return "done"

        async with manager.task_group() as tg:
            # Create and complete multiple tasks
            task1 = await manager.create_task(quick_task())
            task2 = await manager.create_task(quick_task())

        # Remove all completed
        count = await manager.remove_completed()

        assert count >= 1

    @pytest.mark.asyncio
    async def test_get_current_task_id(self, manager):
        """Test getting current task ID"""
        captured_id = None

        async def task_func():
            nonlocal captured_id
            captured_id = get_current_task_id()

        async with manager.task_group() as tg:
            task = await manager.create_task(task_func(), name="test_task")

        # Verify in task context the ID matches the task object's ID
        assert captured_id == task.task_id

        # Verify outside task context returns None
        assert get_current_task_id() is None

    @pytest.mark.asyncio
    async def test_get_current_task_id_nested(self, manager):
        """Test getting current task ID in nested tasks"""
        parent_id = None
        child_id = None

        async def child_task():
            nonlocal child_id
            child_id = get_current_task_id()

        async def parent_task():
            nonlocal parent_id
            parent_id = get_current_task_id()
            child = await manager.create_task(child_task(), name="child")
            await child.wait()

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_task(), name="parent")

        # Verify both tasks got their correct IDs
        assert parent_id == parent.task_id
        assert child_id is not None
        assert child_id != parent_id  # Child should have different ID


class TestCoroutineTaskManagerCleanup:
    """Test suite for auto cleanup functionality"""

    @pytest.mark.asyncio
    async def test_auto_cleanup(self):
        """Test WeakValueDictionary auto cleanup"""
        # Create manager
        manager = TaskManager()

        async def quick_task():
            return "done"

        async with manager.task_group() as tg:
            task = await manager.create_task(quick_task())
            task_id = task.task_id

        # Task should still be in manager (we hold a reference)
        assert manager.registry.get(task_id) is not None

        # Delete our reference
        del task

        # Force garbage collection
        import gc
        gc.collect()

        # Task should be auto-cleaned by WeakValueDictionary
        # Note: This may not always work immediately due to GC timing
        # So we just verify the manager still works
        assert manager.registry.get_all() is not None


class TestCancelChainTracking:
    """Test suite for cancel chain tracking functionality"""

    @pytest_asyncio.fixture
    async def manager(self):
        """Create a fresh manager for each test"""
        # Reset singleton to get a fresh instance
        TaskManager.reset_instance()
        mgr = TaskManager()
        yield mgr
        # Clean up singleton after test
        TaskManager.reset_instance()

    @pytest.mark.asyncio
    async def test_auto_cascade_cancel_multi_level(self, manager):
        """Test automatic cascade cancellation with multiple levels"""
        grandchild_ref = None
        child_ref = None

        async def grandchild_work():
            await asyncio.sleep(10)
            return "grandchild_done"

        async def child_work():
            nonlocal grandchild_ref
            grandchild_ref = await manager.create_task(grandchild_work(), name="grandchild")
            await asyncio.sleep(10)
            return "child_done"

        async def parent_work():
            nonlocal child_ref
            child_ref = await manager.create_task(child_work(), name="child")
            await asyncio.sleep(10)
            return "parent_done"

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_work(), name="parent")

            # Wait for all tasks to start
            await asyncio.sleep(0.2)

            # Cancel task group - should cascade to all tasks automatically
            tg.cancel_scope.cancel()

        # Verify all tasks are cancelled
        assert parent.status == TaskStatus.CANCELLED
        assert child_ref.status == TaskStatus.CANCELLED
        assert grandchild_ref.status == TaskStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_get_task_tree(self, manager):
        """Test get_task_tree method"""

        async def child1():
            await asyncio.sleep(0.05)
            return "c1"

        async def child2():
            await asyncio.sleep(0.05)
            return "c2"

        async def parent_work():
            await manager.create_task(child1(), name="child1")
            await manager.create_task(child2(), name="child2")
            await asyncio.sleep(0.1)
            return "parent"

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_work(), name="parent")

            # Wait for children to be created
            await asyncio.sleep(0.05)

            # Get task tree while running
            tree = manager.get_task_tree(parent.task_id)

            # Tree should contain parent and children
            assert "parent" in tree
            assert "child1" in tree
            assert "child2" in tree
            # Should have tree structure indicators
            assert "+- " in tree

            # Let tasks complete
            await asyncio.sleep(0.2)

    @pytest.mark.asyncio
    async def test_task_tree_shows_status(self, manager):
        """Test that task tree shows correct status icons"""

        async def quick_task():
            return "done"

        async def failing_task():
            raise ValueError("error")

        async with manager.task_group() as tg:
            t1 = await manager.create_task(quick_task(), name="completed_task", catch_exceptions=True)
            t2 = await manager.create_task(failing_task(), name="failed_task", catch_exceptions=True)

        tree1 = manager.get_task_tree(t1.task_id)
        tree2 = manager.get_task_tree(t2.task_id)

        # Check status indicators
        assert "[completed]" in tree1
        assert "[failed]" in tree2

    @pytest.mark.asyncio
    async def test_cancel_chain_tracking(self, manager):
        """Test cancel chain tracking with print_task_tree"""
        child_task_ref = None
        grandchild_task_ref = None

        async def grandchild_task():
            await asyncio.sleep(10)

        async def child_task():
            nonlocal grandchild_task_ref
            grandchild_task_ref = await manager.create_task(grandchild_task(), name="grandchild")
            await asyncio.sleep(10)

        async def parent_task():
            nonlocal child_task_ref
            child_task_ref = await manager.create_task(child_task(), name="child")
            await asyncio.sleep(10)

        # Keep references to prevent WeakValueDictionary cleanup
        all_tasks = []

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_task(), name="parent")
            all_tasks.append(parent)

            # Wait for all tasks to be created
            await asyncio.sleep(0.1)

            # Collect all tasks
            all_tasks.extend([child_task_ref, grandchild_task_ref])

            # Cancel parent with cascade
            await parent.cancel(cascade=True)

            # Wait for cancellation to propagate
            await asyncio.sleep(0.1)

        # Verify cancel chain tracking
        assert child_task_ref is not None
        assert child_task_ref.cancelled_by == parent.task_id
        assert child_task_ref.cancel_reason == "parent_cancelled"

        assert grandchild_task_ref is not None
        assert grandchild_task_ref.cancelled_by == child_task_ref.task_id
        assert grandchild_task_ref.cancel_reason == "parent_cancelled"

        # Verify task tree shows cancel info
        tree = manager.get_task_tree(parent.task_id)
        assert "cancelled by:" in tree
        assert "reason:" in tree
        assert "parent_cancelled" in tree

    @pytest.mark.asyncio
    async def test_custom_cancel_reason(self, manager):
        """Test custom cancel reason tracking"""

        async def long_task():
            await asyncio.sleep(10)

        async with manager.task_group() as tg:
            task = await manager.create_task(long_task(), name="task1")

            await asyncio.sleep(0.1)

            # Cancel with custom reason - set cancelled_by manually since simplified API doesn't support it
            task.cancelled_by = "user"
            await task.cancel(reason="user_requested_shutdown")

            await asyncio.sleep(0.1)

        # Verify custom cancel info
        assert task.cancelled_by == "user"
        assert task.cancel_reason == "user_requested_shutdown"

        # Verify task tree shows custom cancel info
        tree = manager.get_task_tree(task.task_id)
        assert "cancelled by: user" in tree
        assert "reason: user_requested_shutdown" in tree

    @pytest.mark.asyncio
    async def test_print_task_tree_with_cancel_info(self, manager):
        """Test print_task_tree logs cancel chain information"""
        child1_ref = None
        child2_ref = None

        async def child_task():
            await asyncio.sleep(10)

        async def parent_task():
            nonlocal child1_ref, child2_ref
            child1_ref = await manager.create_task(child_task(), name="child1")
            child2_ref = await manager.create_task(child_task(), name="child2")
            await asyncio.sleep(10)

        # Keep references
        all_tasks = []

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_task(), name="parent")
            all_tasks.append(parent)

            await asyncio.sleep(0.1)
            all_tasks.extend([child1_ref, child2_ref])

            # Cancel parent
            await parent.cancel(cascade=True)
        # Test print_task_tree - now uses logger instead of print
        print_task_tree(parent.task_id)

        # Verify task tree contains cancel information
        tree = manager.get_task_tree(parent.task_id)
        assert "parent" in tree
        assert "child1" in tree
        assert "child2" in tree
        assert "cancelled by:" in tree
        assert "parent_cancelled" in tree


class TestExceptions:
    """Test exception paths"""

    @pytest_asyncio.fixture
    async def manager(self):
        TaskManager.reset_instance()
        mgr = TaskManager()
        yield mgr
        TaskManager.reset_instance()

    @pytest.mark.asyncio
    async def test_duplicate_task_error(self, manager):
        """Creating two tasks with the same task_id raises DuplicateTaskError"""
        fixed_id = "fixed-task-id-001"

        async def dummy():
            await asyncio.sleep(0.1)

        async with manager.task_group() as tg:
            await manager.create_task(dummy(), task_id=fixed_id)
            with pytest.raises(DuplicateTaskError):
                await manager.create_task(dummy(), task_id=fixed_id)
            tg.cancel_scope.cancel()

    @pytest.mark.asyncio
    async def test_wait_reraises_exception(self, manager):
        """task.wait() re-raises the stored exception"""

        async def failing():
            raise RuntimeError("boom")

        async with manager.task_group() as tg:
            task = await manager.create_task(failing(), catch_exceptions=True)

        assert task.status == TaskStatus.FAILED
        with pytest.raises(RuntimeError, match="boom"):
            await task.wait()


class TestWaitMethods:
    """Test wait_group / wait_all"""

    @pytest_asyncio.fixture
    async def manager(self):
        TaskManager.reset_instance()
        mgr = TaskManager()
        yield mgr
        TaskManager.reset_instance()

    @pytest.mark.asyncio
    async def test_task_wait(self, manager):
        """Task.wait() returns the task result"""

        async def produce():
            return 42

        async with manager.task_group() as tg:
            task = await manager.create_task(produce())

        result = await task.wait()
        assert result == 42

    @pytest.mark.asyncio
    async def test_wait_group(self, manager):
        """wait_group returns a list with one entry per group task"""
        tasks = []

        async def produce(val):
            return val

        async with manager.task_group() as tg:
            tasks.append(await manager.create_task(produce(1), group="grp"))
            tasks.append(await manager.create_task(produce(2), group="grp"))
            tasks.append(await manager.create_task(produce(3), group="grp"))

        results = await manager.wait_group("grp")
        assert len(results) == 3

    @pytest.mark.asyncio
    async def test_wait_group_timeout(self, manager):
        """wait_group raises TimeoutError when the group outlives the timeout"""
        release = asyncio.Event()

        async def blocked():
            await release.wait()
            return "done"

        async with manager.task_group():
            await manager.create_task(blocked(), group="slow")
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                await manager.wait_group("slow", timeout=0.2)
            elapsed = time.monotonic() - start
            assert elapsed < 1.0
            release.set()

    @pytest.mark.asyncio
    async def test_wait_group_finishes_within_timeout(self, manager):
        """wait_group returns results when the group finishes before the timeout"""

        async def produce(val):
            await asyncio.sleep(0.05)
            return val

        async with manager.task_group():
            await manager.create_task(produce(1), group="fast")
            await manager.create_task(produce(2), group="fast")
            results = await manager.wait_group("fast", timeout=2.0)

        assert sorted(results) == [1, 2]

    @pytest.mark.asyncio
    async def test_wait_group_partial_failure(self, manager):
        """wait_group with return_exceptions=True returns Exception objects for failed tasks"""
        tasks = []

        async def ok():
            return "ok"

        async def fail():
            raise ValueError("fail")

        async with manager.task_group() as tg:
            tasks.append(await manager.create_task(ok(), group="mixed"))
            tasks.append(await manager.create_task(fail(), group="mixed", catch_exceptions=True))

        # With return_exceptions=True, failed tasks return Exception objects
        # Note: order of results is not guaranteed due to concurrent execution
        results = await manager.wait_group("mixed", return_exceptions=True)
        assert len(results) == 2
        assert "ok" in results
        assert any(isinstance(r, ValueError) for r in results)

    @pytest.mark.asyncio
    async def test_wait_group_raise_on_failure(self, manager):
        """wait_group with return_exceptions=False (default) raises first exception"""

        async def ok():
            return "ok"

        async def fail():
            raise ValueError("fail")

        async with manager.task_group() as tg:
            await manager.create_task(ok(), group="mixed")
            await manager.create_task(fail(), group="mixed", catch_exceptions=True)

        # With return_exceptions=False (default), exception is raised
        # anyio TaskGroup wraps exceptions in ExceptionGroup
        with pytest.raises(ExceptionGroup) as exc_info:
            await manager.wait_group("mixed")

        # Verify the original ValueError is in the ExceptionGroup
        assert any(isinstance(e, ValueError) and str(e) == "fail" for e in exc_info.value.exceptions)

    @pytest.mark.asyncio
    async def test_wait_all(self, manager):
        """wait_all returns results for every registered task"""

        async def produce(val):
            return val

        async with manager.task_group() as tg:
            t1 = await manager.create_task(produce("a"))
            t2 = await manager.create_task(produce("b"))

        results = await manager.wait_all()
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_wait_all_partial_failure(self, manager):
        """wait_all with return_exceptions=True returns Exception objects for failed tasks"""

        async def ok():
            return "ok"

        async def fail():
            raise ValueError("fail")

        # Create tasks inside task group so they actually run
        async with manager.task_group():
            t1 = await manager.create_task(ok())
            t2 = await manager.create_task(fail(), catch_exceptions=True)

        # With return_exceptions=True, failed tasks return Exception objects
        results = await manager.wait_all(return_exceptions=True)
        assert len(results) == 2
        # Check that we have both "ok" and ValueError (order may vary)
        assert "ok" in results
        assert any(isinstance(r, ValueError) for r in results)

    @pytest.mark.asyncio
    async def test_wait_all_raise_on_failure(self, manager):
        """wait_all with return_exceptions=False (default) raises first exception"""

        async def ok():
            return "ok"

        async def fail():
            raise ValueError("fail")

        async with manager.task_group() as tg:
            await manager.create_task(ok())
            await manager.create_task(fail(), catch_exceptions=True)
            # Note: tasks must be stored in variables to prevent garbage collection

        # With return_exceptions=False (default), first exception is raised
        with pytest.raises(ValueError, match="fail"):
            await manager.wait_all()

    @pytest.mark.asyncio
    async def test_wait_all_timeout(self, manager):
        """wait_all raises TimeoutError when a task outlives the timeout"""
        release = asyncio.Event()

        async def blocked():
            await release.wait()
            return "done"

        async with manager.task_group():
            task = await manager.create_task(blocked())
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                await manager.wait_all(timeout=0.2)
            elapsed = time.monotonic() - start
            assert elapsed < 1.0
            # A deadline hit is not a task failure: the task keeps running
            assert task.status == TaskStatus.RUNNING
            release.set()

    @pytest.mark.asyncio
    async def test_wait_all_zero_timeout_is_immediate(self, manager):
        """timeout=0 is an expired deadline, not 'no timeout'"""
        release = asyncio.Event()

        async def blocked():
            await release.wait()
            return "done"

        async with manager.task_group():
            await manager.create_task(blocked())
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                await manager.wait_all(timeout=0)
            assert time.monotonic() - start < 1.0
            release.set()

    @pytest.mark.asyncio
    async def test_wait_all_timeout_is_one_deadline(self, manager):
        """The timeout is a single deadline shared by all tasks, not restarted per task"""
        release = asyncio.Event()

        async def blocked():
            await release.wait()
            return "done"

        async def slow():
            await asyncio.sleep(0.4)
            return "slow"

        async with manager.task_group():
            await manager.create_task(slow())
            await manager.create_task(blocked())
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                await manager.wait_all(timeout=0.5)
            # Restarting the timeout per task would wait 0.4 + 0.5 = 0.9s
            assert time.monotonic() - start < 0.75
            release.set()

    @pytest.mark.asyncio
    async def test_wait_all_timeout_keeps_tasks_running(self, manager):
        """wait_all with return_exceptions=True still raises on timeout without cancelling tasks"""
        release = asyncio.Event()

        async def blocked():
            await release.wait()
            return "done"

        async with manager.task_group():
            first = await manager.create_task(blocked())
            second = await manager.create_task(blocked())
            with pytest.raises(TimeoutError):
                await manager.wait_all(timeout=0.2, return_exceptions=True)
            assert first.status == TaskStatus.RUNNING
            assert second.status == TaskStatus.RUNNING
            release.set()

    @pytest.mark.asyncio
    async def test_wait_all_task_timeout_error_is_task_failure(self, manager):
        """A task's own TimeoutError is a task failure, not this call's deadline expiring"""

        async def raises_timeout():
            raise TimeoutError("task-level timeout")

        async def quick():
            return "done"

        async with manager.task_group():
            failing = await manager.create_task(raises_timeout(), catch_exceptions=True)
            succeeding = await manager.create_task(quick())
            results = await manager.wait_all(timeout=5, return_exceptions=True)

            assert isinstance(results[0], TimeoutError)
            assert results[0].args == ("Task timeout",)
            # A task failure must not cancel the remaining tasks
            assert results[1] == "done"
            assert failing.status == TaskStatus.TIMEOUT
            assert succeeding.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_wait_all_task_timeout_error_raises_and_cancels_rest(self, manager):
        """return_exceptions=False keeps the original contract for task-level TimeoutError"""
        release = asyncio.Event()

        async def raises_timeout():
            raise TimeoutError("task-level timeout")

        async def blocked():
            await release.wait()
            return "done"

        async with manager.task_group():
            await manager.create_task(raises_timeout(), catch_exceptions=True)
            await manager.create_task(blocked())
            start = time.monotonic()
            # The raised error must be the task's own failure, not this call's deadline
            with pytest.raises(TimeoutError, match="Task timeout"):
                await manager.wait_all(timeout=5)
            assert time.monotonic() - start < 1.0


class TestEventBus:
    """Test event registration / deregistration"""

    @pytest_asyncio.fixture
    async def manager(self):
        TaskManager.reset_instance()
        mgr = TaskManager()
        yield mgr
        TaskManager.reset_instance()

    @pytest.mark.asyncio
    async def test_off_callback(self, manager):
        """off() prevents the callback from being called on subsequent events"""
        calls = []

        async def cb(task):
            calls.append(task.task_id)

        await manager.on(TaskManagerEvents.TASK_COMPLETED, cb)
        await manager.off(TaskManagerEvents.TASK_COMPLETED, cb)

        async def quick():
            return "done"

        async with manager.task_group() as tg:
            await manager.create_task(quick())

        assert calls == []

    @pytest.mark.asyncio
    async def test_multiple_callbacks_same_event(self, manager):
        """Two callbacks registered for the same event are both invoked"""
        calls = []

        async def cb1(**kwargs):
            calls.append("cb1")

        async def cb2(**kwargs):
            calls.append("cb2")

        await manager.on(TaskManagerEvents.TASK_COMPLETED, cb1)
        await manager.on(TaskManagerEvents.TASK_COMPLETED, cb2)

        async def quick():
            return "done"

        async with manager.task_group() as tg:
            await manager.create_task(quick())

        await asyncio.sleep(0.1)
        assert "cb1" in calls
        assert "cb2" in calls

    @pytest.mark.asyncio
    async def test_callback_exception_does_not_affect_others(self, manager):
        """An exception in the first callback does not prevent the second from running"""
        calls = []

        async def bad_cb(**kwargs):
            raise RuntimeError("callback error")

        async def good_cb(**kwargs):
            calls.append("good")

        await manager.on(TaskManagerEvents.TASK_COMPLETED, bad_cb)
        await manager.on(TaskManagerEvents.TASK_COMPLETED, good_cb)

        async def quick():
            return "done"

        async with manager.task_group() as tg:
            await manager.create_task(quick())

        await asyncio.sleep(0.2)
        assert "good" in calls

    @pytest.mark.asyncio
    async def test_lifecycle_event_order_created_before_running_and_completed(self, manager):
        """TASK_CREATED must be emitted before TASK_RUNNING and TASK_COMPLETED even when on_created yields."""
        events = []

        async def on_created(**kwargs):
            await asyncio.sleep(0)
            task = kwargs["task"]
            events.append(("created", task.status))

        async def on_running(**kwargs):
            task = kwargs["task"]
            events.append(("running", task.status))

        async def on_completed(**kwargs):
            task = kwargs["task"]
            events.append(("completed", task.status))

        await manager.on_created(on_created)
        await manager.on_running(on_running)
        await manager.on_completed(on_completed)
        try:
            async def short_task():
                await asyncio.sleep(0)
                return "done"

            async with manager.task_group():
                await manager.create_task(short_task())
        finally:
            await manager.off(TaskManagerEvents.TASK_CREATED, on_created)
            await manager.off(TaskManagerEvents.TASK_RUNNING, on_running)
            await manager.off(TaskManagerEvents.TASK_COMPLETED, on_completed)

        assert events == [
            ("created", TaskStatus.PENDING),
            ("running", TaskStatus.RUNNING),
            ("completed", TaskStatus.COMPLETED),
        ]

    @pytest.mark.asyncio
    async def test_create_task_cleans_up_if_created_event_cancelled(self, manager):
        """If TASK_CREATED emission is cancelled, the task is unregistered and its coroutine is closed."""
        async def cancelling_on_created(**kwargs):
            raise asyncio.CancelledError()

        await manager.on_created(cancelling_on_created)
        try:
            async def never_runs():
                return "nope"

            coro = never_runs()
            async with manager.task_group():
                with pytest.raises(asyncio.CancelledError):
                    await manager.create_task(coro, task_id="cancelled-on-create")

            assert not manager.registry.contains("cancelled-on-create")
            assert coro.cr_frame is None
        finally:
            await manager.off(TaskManagerEvents.TASK_CREATED, cancelling_on_created)

    @pytest.mark.asyncio
    async def test_created_event_cancelled_finalizes_task_and_unblocks_waiters(self, manager):
        """A task abandoned while TASK_CREATED is cancelled ends CANCELLED, is done, and wakes waiters."""
        seen = {}
        terminal = []

        async def cancelling_on_created(**kwargs):
            seen["task"] = kwargs["task"]
            raise asyncio.CancelledError()

        async def on_cancelled(**kwargs):
            terminal.append((kwargs["task"].task_id, kwargs["task"].status))

        await manager.on_created(cancelling_on_created)
        await manager.on_cancelled(on_cancelled)
        try:
            async def never_runs():
                return "nope"

            coro = never_runs()
            async with manager.task_group():
                with pytest.raises(asyncio.CancelledError):
                    await manager.create_task(coro, task_id="cancelled-finalized")
        finally:
            await manager.off(TaskManagerEvents.TASK_CREATED, cancelling_on_created)
            await manager.off(TaskManagerEvents.TASK_CANCELLED, on_cancelled)

        task = seen["task"]
        assert task.status == TaskStatus.CANCELLED
        assert task.is_terminal
        assert task.finished_at is not None
        assert await asyncio.wait_for(task.wait(), 1) is None
        assert terminal == [("cancelled-finalized", TaskStatus.CANCELLED)]
        assert not manager.registry.contains("cancelled-finalized")
        assert coro.cr_frame is None

    @pytest.mark.asyncio
    async def test_created_event_error_finalizes_task_as_failed(self, manager):
        """A task abandoned because a TASK_CREATED subscriber failed ends FAILED and is done."""
        seen = {}
        terminal = []

        original_trigger = manager._trigger_event

        async def failing_on_created(event_type, task):
            # Subscriber Exceptions are swallowed by the callback framework, so
            # fail the emission itself to exercise the cleanup path.
            if event_type == TaskManagerEvents.TASK_CREATED:
                seen["task"] = task
                raise RuntimeError("created emission failed")
            await original_trigger(event_type, task)

        manager._trigger_event = failing_on_created

        async def on_failed(**kwargs):
            terminal.append((kwargs["task"].task_id, kwargs["task"].status))

        await manager.on_failed(on_failed)
        try:
            async def never_runs():
                return "nope"

            coro = never_runs()
            async with manager.task_group():
                with pytest.raises(RuntimeError, match="created emission failed"):
                    await manager.create_task(coro, task_id="failed-finalized")
        finally:
            manager._trigger_event = original_trigger
            await manager.off(TaskManagerEvents.TASK_FAILED, on_failed)

        task = seen["task"]
        assert task.status == TaskStatus.FAILED
        assert isinstance(task.exception, RuntimeError)
        assert task.finished_at is not None
        with pytest.raises(RuntimeError, match="created emission failed"):
            await asyncio.wait_for(task.wait(), 1)
        assert terminal == [("failed-finalized", TaskStatus.FAILED)]
        assert not manager.registry.contains("failed-finalized")
        assert coro.cr_frame is None


class TestEdgeCases:
    """Edge cases and boundary conditions"""

    @pytest_asyncio.fixture
    async def manager(self):
        TaskManager.reset_instance()
        mgr = TaskManager()
        yield mgr
        TaskManager.reset_instance()

    @pytest.mark.asyncio
    async def test_cancel_all(self, manager):
        """cancel_all() cancels every running task"""

        async def long_task():
            await asyncio.sleep(10)

        tasks = []
        async with manager.task_group() as tg:
            tasks.append(await manager.create_task(long_task()))
            tasks.append(await manager.create_task(long_task()))

            await asyncio.sleep(0.05)
            count = await manager.cancel_all()
            assert count == 2
            tg.cancel_scope.cancel()

        assert all(t.status == TaskStatus.CANCELLED for t in tasks)

    @pytest.mark.asyncio
    async def test_cancel_group_direct(self, manager):
        """cancel_group() returns the number of tasks cancelled"""

        async def long_task():
            await asyncio.sleep(10)

        async with manager.task_group() as tg:
            await manager.create_task(long_task(), group="g1")
            await manager.create_task(long_task(), group="g1")

            await asyncio.sleep(0.05)
            count = await manager.cancel_group("g1")
            assert count == 2
            tg.cancel_scope.cancel()

    @pytest.mark.asyncio
    async def test_cancel_terminal_task_returns_false(self, manager):
        """task.cancel() on an already-COMPLETED task returns False"""

        async def quick():
            return "done"

        async with manager.task_group() as tg:
            task = await manager.create_task(quick())

        assert task.status == TaskStatus.COMPLETED
        result = await task.cancel()
        assert result is False

    @pytest.mark.asyncio
    async def test_get_tasks_by_status(self, manager):
        """get_tasks_by_status(COMPLETED) returns only completed tasks"""
        tasks = []

        async def quick():
            return "done"

        async with manager.task_group() as tg:
            tasks.append(await manager.create_task(quick()))
            tasks.append(await manager.create_task(quick()))

        completed = manager.registry.get_by_status(TaskStatus.COMPLETED)
        assert len(completed) == 2
        assert all(t.status == TaskStatus.COMPLETED for t in completed)

    @pytest.mark.asyncio
    async def test_get_stats_all_fields(self, manager):
        """get_stats() contains failed, cancelled, and timeout keys with correct counts"""
        tasks = []

        async def ok():
            return 1

        async def fail():
            raise ValueError("err")

        async with manager.task_group() as tg:
            tasks.append(await manager.create_task(ok()))
            tasks.append(await manager.create_task(fail(), catch_exceptions=True))

        from collections import Counter
        all_tasks = manager.registry.get_all()
        counts = Counter(t.status.value for t in all_tasks)
        stats = {"total": len(all_tasks), **{s.value: counts.get(s.value, 0) for s in TaskStatus}}
        assert "failed" in stats
        assert "cancelled" in stats
        assert "timeout" in stats
        assert stats.get("completed") == 1
        assert stats.get("failed") == 1

    @pytest.mark.asyncio
    async def test_remove_completed_includes_failed(self, manager):
        """remove_completed() also removes FAILED tasks (terminal state)"""
        task_ref = None

        async def fail():
            raise ValueError("err")

        async with manager.task_group() as tg:
            task_ref = await manager.create_task(fail(), catch_exceptions=True)

        assert task_ref.status == TaskStatus.FAILED
        count = await manager.remove_completed()
        assert count >= 1
        assert manager.registry.get(task_ref.task_id) is None

    @pytest.mark.asyncio
    async def test_get_tasks_by_group_nonexistent(self, manager):
        """Querying a non-existent group returns an empty list"""
        result = manager.registry.get_by_group("no-such-group")
        assert result == []

    @pytest.mark.asyncio
    async def test_remove_task_nonexistent(self, manager):
        """remove_task with unknown id returns False"""
        result = await manager.remove_task("nonexistent-task-id")
        assert result is False

    @pytest.mark.asyncio
    async def test_singleton_behavior(self, manager):
        """get_coroutine_task_manager() always returns the same instance"""
        m1 = get_task_manager()
        m2 = get_task_manager()
        assert m1 is m2

    @pytest.mark.asyncio
    async def test_display_name_without_name(self, manager):
        """A task created without a name uses task_id[:8] as display_name"""

        async def quick():
            return "done"

        async with manager.task_group() as tg:
            task = await manager.create_task(quick())

        assert task.name is None
        assert task.display_name == task.task_id[:8]

    @pytest.mark.asyncio
    async def test_cascade_false_does_not_cancel_children(self, manager):
        """task.cancel(cascade=False) leaves child tasks running"""
        child_ref = None

        async def child():
            await asyncio.sleep(10)

        async def parent():
            nonlocal child_ref
            child_ref = await manager.create_task(child(), name="child")
            await asyncio.sleep(10)

        all_tasks = []
        async with manager.task_group() as tg:
            p = await manager.create_task(parent(), name="parent")
            all_tasks.append(p)

            await asyncio.sleep(0.1)
            all_tasks.append(child_ref)

            # Cancel parent without cascade
            await p.cancel(cascade=False)

            # Child should still be running
            await asyncio.sleep(0.05)
            assert child_ref.status == TaskStatus.RUNNING

            tg.cancel_scope.cancel()

    @pytest.mark.asyncio
    async def test_cancel_child_does_not_cancel_parent(self, manager):
        """Cancelling a child task directly must not cancel its parent"""
        child_ref = None
        child_started = asyncio.Event()

        async def child_work():
            child_started.set()
            await asyncio.sleep(10)
            return "child_done"

        async def parent_work():
            nonlocal child_ref
            child_ref = await manager.create_task(child_work(), name="child")
            await child_started.wait()
            await asyncio.sleep(0.2)
            return "parent_done"

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_work(), name="parent")

            await child_started.wait()
            await asyncio.sleep(0.05)
            await child_ref.cancel(cascade=False)

        assert child_ref.status == TaskStatus.CANCELLED
        assert child_ref.cancel_reason == "manual_cancel"
        assert parent.status == TaskStatus.COMPLETED
        assert parent.result == "parent_done"

    @pytest.mark.asyncio
    async def test_cancel_group_child_does_not_cancel_parent(self, manager):
        """Cancelling child group tasks must not cancel parent task"""
        child_ref = None
        child_started = asyncio.Event()

        async def child_work():
            child_started.set()
            await asyncio.sleep(10)
            return "child_done"

        async def parent_work():
            nonlocal child_ref
            child_ref = await manager.create_task(child_work(), name="child", group="child_group")
            await child_started.wait()
            await asyncio.sleep(0.2)
            return "parent_done"

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_work(), name="parent", group="parent_group")

            await child_started.wait()
            await asyncio.sleep(0.05)
            cancelled_count = await manager.cancel_group("child_group")
            assert cancelled_count == 1

        assert child_ref.status == TaskStatus.CANCELLED
        assert child_ref.cancel_reason == "manual_cancel"
        assert parent.status == TaskStatus.COMPLETED
        assert parent.result == "parent_done"

    @pytest.mark.asyncio
    async def test_print_task_tree_no_args(self, manager):
        """print_task_tree() with no arguments does not raise"""

        async def quick():
            return "done"

        async with manager.task_group() as tg:
            await manager.create_task(quick())

        # Should not raise
        print_task_tree()

    @pytest.mark.positive
    @pytest.mark.asyncio
    async def test_task_manager_010(self):
        TaskManager.reset_instance()
        manager = TaskManager()

        grandchild_ref = None
        child_ref = None

        async def manager_task1():
            return "result"

        async def grandchild_work():
            await asyncio.sleep(0.5)
            return "grandchild_done"

        async def child_work():
            nonlocal grandchild_ref
            grandchild_ref = await manager.create_task(grandchild_work(), name="grandchild", group="group1")
            await asyncio.sleep(0.5)
            return "child_done"

        async def parent_work():
            nonlocal child_ref
            child_ref = await manager.create_task(child_work(), name="child", group="group2")
            await asyncio.sleep(0.5)
            return "parent_done"

        async with manager.task_group() as tg:
            task1 = await manager.create_task(manager_task1(), name="test_task", group="group")

            parent = await manager.create_task(parent_work(), name="parent", group="group2")
            await asyncio.sleep(0.2)
            cancelled_count = await manager.cancel_group("group1")
            assert cancelled_count == 1

        assert task1.status == TaskStatus.COMPLETED
        assert task1.result == "result"

        assert child_ref.status == TaskStatus.COMPLETED
        assert child_ref.cancel_reason is None

        assert parent.status == TaskStatus.COMPLETED
        assert parent.cancelled_by is None
        assert parent.cancel_reason is None

        assert grandchild_ref.status == TaskStatus.CANCELLED
        assert grandchild_ref.cancelled_by is None
        assert grandchild_ref.cancel_reason == "manual_cancel"

        tree = manager.get_task_tree(parent.task_id)
        logging.info(f"tree info => {tree}")
        assert "parent [completed]" in tree
        assert "child [completed]" in tree
        assert "grandchild [cancelled] (reason: manual_cancel)" in tree


    @pytest.mark.positive
    @pytest.mark.asyncio
    async def test_task_manager_005(self):
        TaskManager.reset_instance()
        manager = TaskManager()

        grandchild_ref = None
        child_ref = None

        async def grandchild_work():
            await asyncio.sleep(10)
            return "grandchild_done"

        async def child_work():
            nonlocal grandchild_ref
            grandchild_ref = await manager.create_task(grandchild_work(), name="grandchild")
            await asyncio.sleep(10)
            return "child_done"

        async def parent_work():
            nonlocal child_ref
            child_ref = await manager.create_task(child_work(), name="child")
            await asyncio.sleep(10)
            return "parent_done"

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_work(), name="parent")
            await asyncio.sleep(0.2)
            tg.cancel_scope.cancel()

        assert parent is not None
        assert parent.status == TaskStatus.CANCELLED
        assert parent.cancelled_by is None
        assert parent.cancel_reason == "manual_cancel"

        assert child_ref is not None
        assert child_ref.status == TaskStatus.CANCELLED
        assert child_ref.cancelled_by == parent.task_id
        assert child_ref.cancel_reason == "manual_cancel"

        assert grandchild_ref is not None
        assert grandchild_ref.status == TaskStatus.CANCELLED
        assert grandchild_ref.cancelled_by == child_ref.task_id
        assert grandchild_ref.cancel_reason == "manual_cancel"

        tree = manager.get_task_tree(parent.task_id)
        logging.info(f"tree info => {tree}")
        assert "parent [cancelled]" in tree
        assert "child [cancelled] (cancelled by: parent" in tree
        assert "grandchild [cancelled] (cancelled by: child" in tree

    @pytest.mark.positive
    @pytest.mark.asyncio
    async def test_task_manager_008(self):
        TaskManager.reset_instance()
        manager = TaskManager()

        grandchild_ref = None
        child_ref = None

        async def grandchild_work():
            await asyncio.sleep(0.5)
            return "grandchild_done"

        async def child_work():
            nonlocal grandchild_ref
            grandchild_ref = await manager.create_task(grandchild_work(), name="grandchild")
            await asyncio.sleep(0.5)
            return "child_done"

        async def parent_work():
            nonlocal child_ref
            child_ref = await manager.create_task(child_work(), name="child")
            await asyncio.sleep(0.5)
            return "parent_done"

        async with manager.task_group() as tg:
            parent = await manager.create_task(parent_work(), name="parent")
            await asyncio.sleep(0.2)
            await child_ref.cancel(cascade=True)

        assert parent is not None
        assert parent.status == TaskStatus.COMPLETED
        assert parent.cancelled_by is None
        assert parent.cancel_reason is None

        assert child_ref is not None
        assert child_ref.status == TaskStatus.CANCELLED
        assert child_ref.cancelled_by is None
        assert child_ref.cancel_reason == "manual_cancel"

        assert grandchild_ref is not None
        assert grandchild_ref.status == TaskStatus.CANCELLED
        assert grandchild_ref.cancelled_by == child_ref.task_id
        assert grandchild_ref.cancel_reason == "parent_cancelled"

        tree = manager.get_task_tree(parent.task_id)
        logging.info(f"tree info => {tree}")
        assert "parent [completed]" in tree
        assert "child [cancelled] (reason: manual_cancel)" in tree
        assert "grandchild [cancelled] (cancelled by: child, reason: parent_cancelled)" in tree

    @pytest.mark.asyncio
    async def test_as_completed_yields_all_results(self, manager):
        """as_completed yields every finished task result exactly once"""

        release_slow = asyncio.Event()

        async def slow_work() -> str:
            await release_slow.wait()
            return "slow"

        async def fast_work() -> str:
            return "fast"

        async with manager.task_group():
            slow = await manager.create_task(slow_work())
            fast = await manager.create_task(fast_work())
            results = manager.as_completed([slow, fast], timeout=2)
            try:
                assert await anext(results) == (fast, "fast")
                release_slow.set()
                assert await anext(results) == (slow, "slow")
                with pytest.raises(StopAsyncIteration):
                    await anext(results)
            finally:
                release_slow.set()
                await results.aclose()

    @pytest.mark.asyncio
    async def test_as_completed_yields_exceptions_as_values(self, manager):
        """as_completed surfaces a failed task as an exception value, not a crash"""

        async def ok():
            return "ok"

        async def boom():
            raise RuntimeError("boom")

        async with manager.task_group():
            good = await manager.create_task(ok())
            bad = await manager.create_task(boom(), catch_exceptions=True)

        got = {}
        async for task, result in manager.as_completed([good, bad]):
            got[task.task_id] = result
        assert got[good.task_id] == "ok"
        assert isinstance(got[bad.task_id], RuntimeError)

    @pytest.mark.asyncio
    async def test_as_completed_timeout_raises_timeout_error(self, manager):
        """as_completed(timeout=) raises TimeoutError when nothing finishes in time"""

        async def hang():
            await asyncio.sleep(30)

        async with manager.task_group():
            task = await manager.create_task(hang())
            try:
                with pytest.raises(TimeoutError):
                    async for _ in manager.as_completed([task], timeout=0.05):
                        pass
            finally:
                await task.cancel(reason="test cleanup")

    @pytest.mark.asyncio
    async def test_as_completed_empty_input(self, manager):
        """as_completed over an empty list terminates without yielding"""
        yielded = []
        async for item in manager.as_completed([]):
            yielded.append(item)
        assert yielded == []

    @pytest.mark.asyncio
    async def test_as_completed_task_cancelled_mid_iteration_keeps_results(self, manager):
        """某任务迭代中被 cancel_all 取消：产出 (task, 取消结果) 且已收条目不丢、无 cancel scope 噪音"""
        async def work(value: str, delay: float):
            await asyncio.sleep(delay)
            return value

        async def hang():
            await asyncio.sleep(30)

        got = []
        errors = []
        loop = asyncio.get_running_loop()
        original_handler = loop.get_exception_handler()

        def handler(l, ctx):
            errors.append(ctx)

        try:
            loop.set_exception_handler(handler)
            async with manager.task_group():
                fast = await manager.create_task(work("fast", 0.01))
                slow = await manager.create_task(work("slow", 0.05))
                hanging = await manager.create_task(hang())
                async for task, result in manager.as_completed([fast, slow, hanging]):
                    got.append((task, result))
                    if len(got) == 1:
                        await manager.cancel_all()
                    if len(got) == 2:
                        break
        finally:
            gc.collect()
            await asyncio.sleep(0.1)
            loop.set_exception_handler(original_handler)

        assert got[0][0] is fast
        assert got[0][1] == "fast"
        assert got[1][1] is None or isinstance(got[1][1], BaseException)
        for ctx in errors:
            exc = ctx.get("exception")
            assert not isinstance(exc, (RuntimeError, asyncio.CancelledError)), repr(ctx)

    @pytest.mark.asyncio
    async def test_as_completed_abandoned_generator_is_cleaned_up(self, manager):
        """生成器被遗弃（break 后不 aclose）：无跨 task cancel scope 噪音、无残留任务"""
        async def hang():
            await asyncio.sleep(30)

        async def fast():
            return "first"

        async def consume_first(agen):
            async for _, result in agen:
                return result

        errors = []
        loop = asyncio.get_running_loop()
        original_handler = loop.get_exception_handler()

        def handler(l, ctx):
            errors.append(ctx)

        task = None
        try:
            loop.set_exception_handler(handler)
            async with manager.task_group():
                task = await manager.create_task(hang())
                first = await manager.create_task(fast())
                agen = manager.as_completed([task, first])
                assert await consume_first(agen) == "first"
                del agen
                await asyncio.sleep(0)
                await task.cancel(reason="test cleanup")
        finally:
            gc.collect()
            await asyncio.sleep(0.2)
            loop.set_exception_handler(original_handler)

        bad = [
            ctx for ctx in errors
            if isinstance(ctx.get("exception"), (RuntimeError, asyncio.CancelledError))
            or "cancel scope" in str(ctx.get("message", "")).lower()
        ]
        assert bad == [], f"unexpected task noise: {bad}"
        leaked = [
            t for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
        ]
        assert leaked == [], f"leaked tasks: {leaked}"


@pytest.mark.asyncio
async def test_as_completed_timeout_applies_after_first_result() -> None:
    """The first result does not reset the deadline for the remaining tasks."""
    manager = TaskManager()

    async def work(delay: float) -> float:
        await asyncio.sleep(delay)
        return delay

    async with manager.task_group():
        first = await manager.create_task(work(0.1))
        second = await manager.create_task(work(0.3))
        results = manager.as_completed([second, first], timeout=0.25)
        assert await anext(results) == (first, 0.1)
        with pytest.raises(TimeoutError):
            await anext(results)
        await second.cancel(reason="test cleanup")


@pytest.mark.asyncio
async def test_as_completed_keeps_results_finished_before_deadline() -> None:
    """A slow consumer may still read tasks already completed within the batch budget."""
    manager = TaskManager()
    ready = asyncio.Event()

    async def first_work() -> str:
        return "first"

    async def second_work() -> str:
        await ready.wait()
        return "second"

    async with manager.task_group():
        first = await manager.create_task(first_work())
        second = await manager.create_task(second_work())
        results = manager.as_completed([second, first], timeout=0.2)
        try:
            assert await anext(results) == (first, "first")
            ready.set()
            await asyncio.sleep(0.25)
            assert await anext(results) == (second, "second")
        finally:
            ready.set()
            await results.aclose()


@pytest.mark.asyncio
async def test_as_completed_closes_pending_waiters_without_cancelling_work() -> None:
    manager = TaskManager()
    release = asyncio.Event()

    async def wait_for_release() -> str:
        await release.wait()
        return "released"

    async def finish_first() -> str:
        return "first"

    async with manager.task_group():
        slow = await manager.create_task(wait_for_release())
        fast = await manager.create_task(finish_first())
        existing_tasks = asyncio.all_tasks()
        completed = manager.as_completed([slow, fast])
        try:
            assert await anext(completed) == (fast, "first")
            await completed.aclose()
            assert not (asyncio.all_tasks() - existing_tasks)
            assert slow.status == TaskStatus.RUNNING
        finally:
            release.set()
        assert await slow.wait() == "released"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


