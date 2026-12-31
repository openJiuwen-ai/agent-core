# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""
Task Manager Module

This module implements the core functionality of task management, including:
- TaskManagerState: Task manager state for serialization and restoration
- TaskManager: Task manager responsible for CRUD operations, status management,
priority management, and hierarchical relationship management

Main Features:
- Task CRUD operations (Create, Read, Update, Delete)
- Task execution status management (submitted, working, paused, completed, etc.)
- Task priority management (supports querying and sorting by priority)
- Task hierarchical relationship management (parent-child task relationships)

Index Structure:
- _priority_index: Priority index for fast task lookup by priority
- _parent_to_children: Parent-to-children relationship index for fast child task lookup
- _child_to_parent: Child-to-parent relationship index for fast parent task lookup
- _root_tasks: Root task set for fast root task lookup
"""

import asyncio
from collections import defaultdict
from typing import (
    Callable,
    Dict,
    List,
    Optional,
    Set,
    Union,
)

from pydantic import BaseModel, model_validator
from typing_extensions import Literal

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.controller.config import ControllerConfig
from openjiuwen.core.controller.schema import Task, TaskStatus

# DeepAgent round tasks; conversation history lives in ContextEngine, so terminal
# payloads can be dropped without affecting multi-turn model context.
_DEEP_AGENT_TASK_TYPE = "deep_agent_task"
_TERMINAL_TASK_STATUSES = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELED,
    }
)


class TaskManagerState(BaseModel):
    """Task Manager State

    Used for serialization and restoration of task manager state.
    """

    tasks: Dict[str, Task]
    priority_index: Dict[int, List[str]]
    parent_to_children: Dict[str, Set[str]]
    children_to_parent: Dict[str, str]
    root_tasks: Set[str]


class TaskView(BaseModel):
    """Lightweight read-only projection for scheduler / cancel paths."""

    task_id: str
    session_id: str
    task_type: str
    status: TaskStatus
    priority: int = 1


class TaskFilter(BaseModel):
    """Task Filter

    Used to filter tasks in get_task, remove_task, and pop_task methods.
    All fields are optional and can be combined for complex filtering.

    task_id: Task ID, can be a single ID or a list of IDs
    session_id: Session ID
    user_id: User ID
    priority: Priority
    status: Task execution status
    statuses: Multiple allowed statuses (OR). Ignored when status is set.
    with_children: Whether to include child tasks
    is_root: Whether to only query root tasks
    """

    task_id: Optional[Union[str, List[str]]] = None
    session_id: Optional[str] = None
    user_id: Optional[str] = None
    priority: Optional[Union[int, Literal["highest"]]] = None
    status: Optional[TaskStatus] = None
    statuses: Optional[List[TaskStatus]] = None
    with_children: bool = False
    is_root: bool = False

    @model_validator(mode="after")
    def validate_at_least_one_filter(self):
        """Validate that at least one filter parameter is not None

        Ensures that at least one of the filter parameters (task_id, session_id,
        user_id, priority, status, statuses, or is_root) is set to a non-None value.

        Returns:
            TaskFilter: The validated TaskFilter instance

        Raises:
            BaseError: If all filter parameters are None
        """
        params_to_check = [
            self.task_id,
            self.session_id,
            self.user_id,
            self.priority,
            self.status,
            self.statuses,
        ]

        all_params_empty = all(param is None for param in params_to_check) and not self.is_root
        if all_params_empty:
            raise build_error(
                StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR,
                error_msg="At least one filter parameter (task_id, session_id, "
                "user_id, priority, status, statuses, or is_root) must be provided",
            )
        if self.statuses is not None and len(self.statuses) == 0:
            raise build_error(
                StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR,
                error_msg="statuses must be a non-empty list when provided",
            )
        return self


class TaskManager:
    """Task Manager

    Responsible for task CRUD operations, status management, priority management,
    and hierarchical relationship management.
    Provides efficient index structures for fast task queries.
    """

    def __init__(self, config):
        """Initialize task manager

        Args:
            config: Agent configuration dictionary
        """
        self._config: ControllerConfig = config
        self.tasks: Dict[str, Task] = {}  # task_id -> Task

        # ==================== Priority Index ====================
        # Priority index: priority -> List[task_id]
        # Used for fast task lookup and sorting by priority
        self._priority_index: Dict[int, List[str]] = defaultdict(list)  # priority_index -> List[Task]

        # ==================== Hierarchical Relationship Index ====================
        # Parent-to-children relationship index: parent_task_id -> Set[child_task_id]
        # Used for fast lookup of all direct child tasks of a task
        self._parent_to_children: Dict[str, Set[str]] = defaultdict(set)

        # Child-to-parent relationship index: child_task_id -> parent_task_id
        # Used for fast lookup of a task's parent task
        self._child_to_parent: Dict[str, str] = {}

        # Root task set: stores all task IDs that have no parent task
        # Used for fast lookup of root tasks (is_root=True queries)
        self._root_tasks: Set[str] = set()

        # Async lock for thread-safe operations in parallel scenarios
        self._lock: asyncio.Lock = asyncio.Lock()

        # Synchronous callback invoked (outside lock)
        # when a task enters SUBMITTED status.
        self._on_task_submitted: Optional[Callable[[], None]] = None

    def set_on_task_submitted(self, callback: Optional[Callable[[], None]]) -> None:
        """Register callback for task-submitted events.

        Args:
            callback: Callable to invoke when a task
                enters SUBMITTED status, or None to
                clear.
        """
        self._on_task_submitted = callback

    def _notify_if_submitted(
        self,
        tasks: List[Task],
    ) -> None:
        """Fire callback if any task is SUBMITTED.

        Called outside the lock after add_task or
        update_task_status modifies task state.

        Args:
            tasks: Tasks that were just added/updated.
        """
        if self._on_task_submitted is None:
            return
        for t in tasks:
            if t.status == TaskStatus.SUBMITTED:
                self._on_task_submitted()
                return

    @property
    def config(self):
        """Get configuration"""
        return self._config

    @config.setter
    def config(self, config: ControllerConfig):
        """Update configuration"""
        self._config = config

    def _config_int(self, name: str, default: int) -> int:
        """Read an int knobs from ControllerConfig or legacy dict configs."""
        cfg = self._config
        if cfg is None:
            return default
        if isinstance(cfg, dict):
            return int(cfg.get(name, default))
        return int(getattr(cfg, name, default))

    @staticmethod
    def _status_matches(task: Task, task_filter: TaskFilter) -> bool:
        if task_filter.status is not None:
            return task.status == task_filter.status
        if task_filter.statuses:
            return task.status in task_filter.statuses
        return True

    @staticmethod
    def _has_secondary_filter(task_filter: TaskFilter) -> bool:
        """True when status/statuses/user_id filters require scanning all tasks."""
        if task_filter.status is not None:
            return True
        if task_filter.statuses is not None:
            return True
        return task_filter.user_id is not None

    def _shrink_terminal_payload_locked(self, task: Task) -> None:
        """Drop heavy fields on terminal deep-agent tasks (ContextEngine keeps chat)."""
        if task.task_type != _DEEP_AGENT_TASK_TYPE:
            return
        # Use empty list (not None) so callers that iterate/extend inputs stay safe.
        task.inputs = []
        task.outputs = []
        max_chars = self._config_int("task_description_max_chars", 512)
        if not task.description:
            return
        if max_chars <= 0:
            task.description = ""
        elif len(task.description) > max_chars:
            task.description = task.description[:max_chars]

    def _remove_task_ids_locked(self, task_ids_to_remove: Set[str]) -> None:
        """Remove tasks and keep priority/parent/root indexes consistent."""
        for tid in task_ids_to_remove:
            if tid not in self.tasks:
                continue

            task = self.tasks[tid]

            if task.priority in self._priority_index:
                try:
                    self._priority_index[task.priority].remove(tid)
                except ValueError:
                    pass

            if task.parent_task_id:
                if task.parent_task_id in self._parent_to_children:
                    self._parent_to_children[task.parent_task_id].discard(tid)
                if tid in self._child_to_parent:
                    del self._child_to_parent[tid]
            else:
                if tid in self._root_tasks:
                    self._root_tasks.remove(tid)

            if tid in self._parent_to_children:
                children = self._parent_to_children[tid].copy()
                for child_id in children:
                    if child_id not in task_ids_to_remove and child_id in self.tasks:
                        child_task = self.tasks[child_id]
                        child_task.parent_task_id = None
                        self._root_tasks.add(child_id)
                        if child_id in self._child_to_parent:
                            del self._child_to_parent[child_id]
                del self._parent_to_children[tid]

            del self.tasks[tid]

    async def get_state(self) -> TaskManagerState:
        """Get task manager state

        Returns:
            TaskManagerState: Task manager state object
        """
        async with self._lock:
            return TaskManagerState(
                tasks={k: v.model_copy(deep=True) for k, v in self.tasks.items()},
                priority_index=dict(self._priority_index),
                parent_to_children={k: v.copy() for k, v in self._parent_to_children.items()},
                children_to_parent=self._child_to_parent.copy(),
                root_tasks=self._root_tasks.copy(),
            )

    async def get_session_state(self, session_id: str) -> TaskManagerState:
        """Snapshot only the tasks and indexes owned by one session."""
        async with self._lock:
            task_ids = {task_id for task_id, task in self.tasks.items() if task.session_id == session_id}
            priority_index = {}
            for priority, ids in self._priority_index.items():
                session_ids = [task_id for task_id in ids if task_id in task_ids]
                if session_ids:
                    priority_index[priority] = session_ids
            return TaskManagerState(
                tasks={
                    task_id: task.model_copy(deep=True) for task_id, task in self.tasks.items() if task_id in task_ids
                },
                priority_index=priority_index,
                parent_to_children={
                    parent: children & task_ids
                    for parent, children in self._parent_to_children.items()
                    if parent in task_ids
                },
                children_to_parent={
                    child: parent
                    for child, parent in self._child_to_parent.items()
                    if child in task_ids and parent in task_ids
                },
                root_tasks=self._root_tasks & task_ids,
            )

    async def replace_session_state(self, session_id: str, state: Optional[TaskManagerState]) -> None:
        """Atomically replace one session's tasks without changing other sessions."""
        async with self._lock:
            restored = {
                task_id: task.model_copy(deep=True)
                for task_id, task in (state.tasks.items() if state is not None else ())
                if task.session_id == session_id
            }
            other_tasks = {task_id: task for task_id, task in self.tasks.items() if task.session_id != session_id}
            collision = restored.keys() & other_tasks.keys()
            if collision:
                raise build_error(
                    StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR,
                    error_msg=f"Task ID already belongs to another session: {next(iter(collision))}",
                )

            # Keep the existing priority order of other sessions, then append
            # this session's saved order. Older snapshots may contain other
            # sessions' tasks, so only use IDs from `restored`.
            priority_index = defaultdict(
                list,
                {
                    priority: [task_id for task_id in ids if task_id in other_tasks]
                    for priority, ids in self._priority_index.items()
                },
            )
            restored_ids = set()
            if state is not None:
                for priority, ids in state.priority_index.items():
                    for task_id in ids:
                        if (
                            task_id in restored
                            and task_id not in restored_ids
                            and restored[task_id].priority == priority
                        ):
                            priority_index[priority].append(task_id)
                            restored_ids.add(task_id)
            for task_id, task in restored.items():
                if task_id not in restored_ids:
                    priority_index[task.priority].append(task_id)

            self.tasks = {**other_tasks, **restored}
            self._priority_index = priority_index
            self._parent_to_children = defaultdict(set)
            self._child_to_parent = {}
            self._root_tasks = set()
            for task_id, task in self.tasks.items():
                if task.parent_task_id:
                    self._parent_to_children[task.parent_task_id].add(task_id)
                    self._child_to_parent[task_id] = task.parent_task_id
                else:
                    self._root_tasks.add(task_id)

    async def load_state(self, state: TaskManagerState) -> None:
        """Load task manager state

        Args:
            state: Task manager state object
        """
        async with self._lock:
            self.tasks = state.tasks.copy()
            self._priority_index = defaultdict(list, state.priority_index)
            self._parent_to_children = defaultdict(set, {k: v.copy() for k, v in state.parent_to_children.items()})
            self._child_to_parent = state.children_to_parent.copy()
            self._root_tasks = state.root_tasks.copy()

    async def clear_state(self) -> None:
        """Clear all task manager state

        Clears all tasks and internal index structures.
        Used when no saved state exists or state restoration fails.
        """
        async with self._lock:
            self.tasks.clear()
            self._priority_index.clear()
            self._parent_to_children.clear()
            self._child_to_parent.clear()
            self._root_tasks.clear()

    # ==================== Task CRUD Operations ====================
    async def add_task(self, task: Union[Task, List[Task]]):
        """Add task(s) to task queue

        Args:
            task: Single task or list of tasks
        """
        tasks = [task] if isinstance(task, Task) else task
        async with self._lock:
            for t in tasks:
                # Add task to dictionary
                if t.task_id in self.tasks:
                    raise build_error(
                        StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR, error_msg=f"{t.task_id} already exists!"
                    )
                self.tasks[t.task_id] = t.model_copy(deep=True)

                # Update priority index
                self._priority_index[t.priority].append(t.task_id)

                # Update hierarchical relationship index
                if t.parent_task_id:
                    self._parent_to_children[t.parent_task_id].add(t.task_id)
                    self._child_to_parent[t.task_id] = t.parent_task_id
                    # If this task was previously a root task, remove it from root task set
                    if t.task_id in self._root_tasks:
                        self._root_tasks.remove(t.task_id)
                else:
                    # No parent task, add to root task set
                    self._root_tasks.add(t.task_id)

        # Notify outside lock
        self._notify_if_submitted(tasks)

    async def get_task(
        self,
        task_filter: Optional[TaskFilter] = None,
        *,
        deep_copy: bool = True,
    ) -> List["Task"]:
        """Query tasks

        Query tasks based on multiple conditions, supporting various query methods.

        Args:
            task_filter: TaskFilter object containing filter criteria. If None, returns all tasks.
            deep_copy: When True (default), return deep copies safe for external mutation.
                Framework-internal read-only callers may pass False to avoid deepcopy churn.

        Returns:
            List[Task]: List of matching tasks
        """
        async with self._lock:
            # Handle None case - return all tasks
            if task_filter is None:
                result_tasks = list(self.tasks.values())
            else:
                result_tasks = []
                candidate_ids = set()

                # Query by task_id
                if task_filter.task_id is not None:
                    task_ids = [task_filter.task_id] if isinstance(task_filter.task_id, str) else task_filter.task_id
                    candidate_ids.update(task_ids)

                # Query by session_id
                if task_filter.session_id is not None:
                    for t in self.tasks.values():
                        if t.session_id == task_filter.session_id:
                            candidate_ids.add(t.task_id)

                # Query by priority
                if task_filter.priority is not None:
                    # "highest" is not supported in get_task (only in pop_task)
                    if task_filter.priority == "highest":
                        raise build_error(
                            StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR,
                            error_msg="Priority 'highest' is not supported in get_task, use pop_task instead",
                        )

                    if isinstance(task_filter.priority, int) and task_filter.priority in self._priority_index:
                        candidate_ids.update(self._priority_index[task_filter.priority])

                # Query by is_root
                if task_filter.is_root:
                    candidate_ids.update(self._root_tasks)

                # If no primary query conditions are specified (task_id, session_id, priority, is_root),
                # but status/statuses or user_id filters are provided, we need to check all tasks
                has_primary_filter = (
                    task_filter.task_id is not None
                    or task_filter.session_id is not None
                    or task_filter.priority is not None
                    or task_filter.is_root
                )

                # If we only have status or user_id filters (no primary filters), check all tasks
                if not has_primary_filter and self._has_secondary_filter(task_filter):
                    candidate_ids = set(self.tasks.keys())

                # Filter tasks
                for tid in candidate_ids:
                    if tid not in self.tasks:
                        continue
                    task = self.tasks[tid]

                    # Apply other filter conditions
                    if not self._status_matches(task, task_filter):
                        continue
                    if task_filter.user_id is not None:
                        # user_id is not in Task model, may be stored in metadata
                        if task.metadata and task.metadata.get("user_id") != task_filter.user_id:
                            continue
                        elif task.metadata is None or "user_id" not in task.metadata:
                            continue

                    result_tasks.append(task)

                # Handle with_children and is_recursive
                if task_filter.with_children:
                    children_ids = set()
                    for task in result_tasks:
                        if task.task_id in self._parent_to_children:
                            self._collect_all_children(task.task_id, children_ids)

                    # Add child tasks
                    for cid in children_ids:
                        if cid in self.tasks:
                            result_tasks.append(self.tasks[cid])

            if not deep_copy:
                return result_tasks
            # Return deep copies to prevent external modifications to internal state
            return [task.model_copy(deep=True) for task in result_tasks]

    async def list_task_views(
        self,
        task_filter: Optional[TaskFilter] = None,
    ) -> List[TaskView]:
        """Return lightweight projections for read-only scheduler/cancel paths."""
        tasks = await self.get_task(task_filter, deep_copy=False)
        return [
            TaskView(
                task_id=task.task_id,
                session_id=task.session_id,
                task_type=task.task_type,
                status=task.status,
                priority=task.priority,
            )
            for task in tasks
        ]

    async def prune_finished(
        self,
        *,
        keep_last: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> int:
        """Drop oldest terminal tasks beyond keep_last.

        Call this *after* terminal completion/failure/cancel events have been
        published for the affected session, so callers can still ``get_task``
        the just-finished task for event payloads.

        Args:
            keep_last: Override for config.task_history_limit. 0 drops all terminal tasks.
            session_id: When set, only prune terminal tasks for that session.
                Prefer passing session_id to avoid cross-session side effects.

        Returns:
            Number of removed tasks.
        """
        limit = self._config_int("task_history_limit", 100) if keep_last is None else keep_last
        if limit < 0:
            limit = 0

        async with self._lock:
            finished: List[str] = []
            for tid, task in self.tasks.items():
                if task.status not in _TERMINAL_TASK_STATUSES:
                    continue
                if session_id is not None and task.session_id != session_id:
                    continue
                finished.append(tid)
            if limit == 0:
                victims = finished
            else:
                victims = finished[:-limit] if len(finished) > limit else []
            if not victims:
                return 0
            victim_set = set(victims)
            self._remove_task_ids_locked(victim_set)
            return len(victim_set)

    def _collect_all_children(self, parent_id: str, children_set: Set[str]):
        """Recursively collect all child task IDs

        Args:
            parent_id: Parent task ID
            children_set: Set for storing child task IDs
        """
        if parent_id in self._parent_to_children:
            for child_id in self._parent_to_children[parent_id]:
                children_set.add(child_id)
                self._collect_all_children(child_id, children_set)

    async def pop_task(
        self,
        task_filter: Optional[TaskFilter],
    ) -> List["Task"]:
        """Pop tasks (query and remove)

        Query tasks and remove them from the task manager. Parameters are the same as get_task.

        Args:
            task_filter: TaskFilter object containing filter criteria. Cannot be None.

        Returns:
            List[Task]: List of matching tasks (already removed from manager)
        """
        if task_filter is None:
            raise build_error(
                StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR, error_msg="task_filter cannot be None in pop_task"
            )

        async with self._lock:
            # Handle the highest priority
            if task_filter.priority is not None and task_filter.priority == "highest":
                return self._pop_highest_locked(task_filter)

            tasks = self._query_tasks_locked(task_filter)
            return self._pop_locked(tasks)

    def _pop_highest_locked(self, task_filter: TaskFilter) -> List["Task"]:
        """Pop matching tasks from the highest priority bucket that has matches.

        Iterate priority buckets high to low instead of picking just
        max(keys()): task removal leaves emptied bucket keys behind (the
        indexes only drop task ids), so the top bucket can be empty; and a top
        bucket whose tasks all fail the caller's status/user_id filters must
        not mask matching tasks in lower buckets. The concrete priority is
        resolved per bucket on a copy of the filter — mutating
        ``task_filter.priority`` would pin a reused filter to that level and
        stop the downgrade scan on the next ``pop_task`` call.
        """
        for prio in sorted(self._priority_index.keys(), reverse=True):
            if not self._priority_index[prio]:
                continue
            bucket_filter = task_filter.model_copy(deep=True)
            bucket_filter.priority = prio
            matches = self._query_tasks_locked(bucket_filter)
            if matches:
                return self._pop_locked(matches)
        return []

    def _query_tasks_locked(
        self,
        task_filter: TaskFilter,
    ) -> List["Task"]:
        """Collect tasks matching ``task_filter`` (caller must hold the lock).

        Same query body as get_task's inline logic: candidates come from the
        primary conditions (task_id / session_id / priority / is_root); when
        only secondary filters (status/statuses, user_id) are given, all tasks
        are candidates. Secondary conditions plus with_children then narrow the
        result.
        """
        result_tasks = []
        candidate_ids = set()

        # Query by task_id
        if task_filter.task_id is not None:
            task_ids = [task_filter.task_id] if isinstance(task_filter.task_id, str) else task_filter.task_id
            candidate_ids.update(task_ids)

        # Query by session_id
        if task_filter.session_id is not None:
            for t in self.tasks.values():
                if t.session_id == task_filter.session_id:
                    candidate_ids.add(t.task_id)

        # Query by priority
        if task_filter.priority is not None:
            if isinstance(task_filter.priority, int) and task_filter.priority in self._priority_index:
                candidate_ids.update(self._priority_index[task_filter.priority])

        # Query by is_root
        if task_filter.is_root:
            candidate_ids.update(self._root_tasks)

        # If no primary query conditions are specified (task_id, session_id, priority, is_root),
        # but status/statuses or user_id filters are provided, we need to check all tasks
        has_primary_filter = (
            task_filter.task_id is not None
            or task_filter.session_id is not None
            or task_filter.priority is not None
            or task_filter.is_root
        )

        # If we only have status or user_id filters (no primary filters), check all tasks
        if not has_primary_filter and self._has_secondary_filter(task_filter):
            candidate_ids = set(self.tasks.keys())

        # Filter tasks
        for tid in candidate_ids:
            if tid not in self.tasks:
                continue
            task = self.tasks[tid]

            # Apply other filter conditions
            if not self._status_matches(task, task_filter):
                continue
            if task_filter.user_id is not None:
                # user_id is not in Task model, may be stored in metadata
                if task.metadata and task.metadata.get("user_id") != task_filter.user_id:
                    continue
                elif task.metadata is None or "user_id" not in task.metadata:
                    continue

            result_tasks.append(task)

        # Handle with_children and is_recursive
        if task_filter.with_children:
            children_ids = set()
            for task in result_tasks:
                if task.task_id in self._parent_to_children:
                    self._collect_all_children(task.task_id, children_ids)

            # Add child tasks
            for cid in children_ids:
                if cid in self.tasks:
                    result_tasks.append(self.tasks[cid])

        return result_tasks

    def _pop_locked(self, tasks: List["Task"]) -> List["Task"]:
        """Deep-copy ``tasks`` and remove them from the manager (lock held)."""
        # Collect all task IDs to remove
        task_ids_to_remove_set = {task.task_id for task in tasks}

        # Create deep copies before removing from internal state
        tasks_to_return = [task.model_copy(deep=True) for task in tasks]

        # Remove tasks from manager
        self._remove_task_ids_locked(task_ids_to_remove_set)

        return tasks_to_return

    async def update_task(self, task: Union[Task, List[Task]]) -> bool:
        """Update task(s)

        Update task information. If the task does not exist, it will not create a new task.

        Args:
            task: Task(s) to update, can be a single task or a list of tasks

        Returns:
            bool: Whether the update was successful
        """
        tasks = [task] if isinstance(task, Task) else task
        updated_tasks: List[Task] = []
        async with self._lock:
            all_success = True

            for t in tasks:
                if t.task_id not in self.tasks:
                    all_success = False
                    continue

                updated_tasks.append(t)
                old_task = self.tasks[t.task_id]

                # Update task. Store a deep copy so later mutation of the
                # caller's object cannot bypass the lock and corrupt internal
                # state or the priority index (consistent with get_task and
                # the other copy sites).
                self.tasks[t.task_id] = t.model_copy(deep=True)

                # Update priority index
                # Always remove from old priority index first
                if old_task.priority in self._priority_index:
                    try:
                        self._priority_index[old_task.priority].remove(t.task_id)
                    except ValueError:
                        pass
                # Always add to new priority index
                if t.task_id not in self._priority_index.get(t.priority, []):
                    self._priority_index[t.priority].append(t.task_id)

                # If parent_task_id changed, update hierarchical relationship index
                if old_task.parent_task_id != t.parent_task_id:
                    # Remove from old parent task relationship
                    if old_task.parent_task_id:
                        if old_task.parent_task_id in self._parent_to_children:
                            self._parent_to_children[old_task.parent_task_id].discard(t.task_id)
                        if t.task_id in self._child_to_parent:
                            del self._child_to_parent[t.task_id]
                        # If old parent task has no children left, no special handling needed

                    # Update new parent task relationship
                    if t.parent_task_id:
                        self._parent_to_children[t.parent_task_id].add(t.task_id)
                        self._child_to_parent[t.task_id] = t.parent_task_id
                        # Remove from root task set
                        if t.task_id in self._root_tasks:
                            self._root_tasks.remove(t.task_id)
                    else:
                        # No parent task, add to root task set
                        self._root_tasks.add(t.task_id)
                        # Remove from child-to-parent relationship index
                        if t.task_id in self._child_to_parent:
                            del self._child_to_parent[t.task_id]

        # Notify outside the lock when an update re-submits a task (e.g. resume
        # intent), mirroring add_task / update_task_status behaviour.
        self._notify_if_submitted(updated_tasks)
        return all_success

    async def remove_task(
        self,
        task_filter: Optional[TaskFilter],
    ):
        """Remove task(s)

        Remove tasks based on conditions, supports removing child tasks.

        Args:
            task_filter: TaskFilter object containing filter criteria. Cannot be None.

        Raises:
            BaseError: If task_filter is None or no filter criteria are provided
        """
        if task_filter is None:
            raise build_error(
                StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR, error_msg="task_filter cannot be None in remove_task"
            )

        async with self._lock:
            # Get tasks to remove
            # Convert priority: "highest" is not supported in remove_task,
            # string representations should be converted to int
            priority_value = task_filter.priority
            if isinstance(task_filter.priority, str):
                if task_filter.priority == "highest":
                    raise build_error(
                        StatusCode.AGENT_CONTROLLER_TASK_PARAM_ERROR,
                        error_msg="Priority 'highest' is not supported in remove_task",
                    )
                priority_value = int(task_filter.priority)

            filter_for_get = TaskFilter(
                task_id=task_filter.task_id,
                session_id=task_filter.session_id,
                user_id=task_filter.user_id,
                priority=priority_value,
                status=task_filter.status,
                statuses=task_filter.statuses,
                with_children=task_filter.with_children,
                is_root=task_filter.is_root,
            )

            # Inline get_task logic since we're already in lock
            if filter_for_get is None:
                tasks_to_remove = list(self.tasks.values())
            else:
                result_tasks = []
                candidate_ids = set()

                # Query by task_id
                if filter_for_get.task_id is not None:
                    if isinstance(filter_for_get.task_id, str):
                        task_ids = [filter_for_get.task_id]
                    else:
                        task_ids = filter_for_get.task_id
                    candidate_ids.update(task_ids)

                # Query by session_id
                if filter_for_get.session_id is not None:
                    for t in self.tasks.values():
                        if t.session_id == filter_for_get.session_id:
                            candidate_ids.add(t.task_id)

                # Query by priority
                if filter_for_get.priority is not None:
                    if isinstance(filter_for_get.priority, int) and filter_for_get.priority in self._priority_index:
                        candidate_ids.update(self._priority_index[filter_for_get.priority])

                # Query by is_root
                if filter_for_get.is_root:
                    candidate_ids.update(self._root_tasks)

                # If no primary query conditions are specified (task_id, session_id, priority, is_root),
                # but status/statuses or user_id filters are provided, we need to check all tasks
                has_primary_filter = (
                    filter_for_get.task_id is not None
                    or filter_for_get.session_id is not None
                    or filter_for_get.priority is not None
                    or filter_for_get.is_root
                )

                # If we only have status or user_id filters (no primary filters), check all tasks
                if not has_primary_filter and self._has_secondary_filter(filter_for_get):
                    candidate_ids = set(self.tasks.keys())

                # Filter tasks
                for tid in candidate_ids:
                    if tid not in self.tasks:
                        continue
                    task = self.tasks[tid]

                    # Apply other filter conditions
                    if not self._status_matches(task, filter_for_get):
                        continue
                    if filter_for_get.user_id is not None:
                        # user_id is not in Task model, may be stored in metadata
                        if task.metadata and task.metadata.get("user_id") != filter_for_get.user_id:
                            continue
                        elif task.metadata is None or "user_id" not in task.metadata:
                            continue

                    result_tasks.append(task)

                # Handle with_children and is_recursive
                if filter_for_get.with_children:
                    children_ids = set()
                    for task in result_tasks:
                        if task.task_id in self._parent_to_children:
                            self._collect_all_children(task.task_id, children_ids)

                    # Add child tasks
                    for cid in children_ids:
                        if cid in self.tasks:
                            result_tasks.append(self.tasks[cid])

                tasks_to_remove = result_tasks

            # Collect all task IDs to remove (including child tasks)
            # Note: get_task with with_children=True already returns all children recursively,
            # so we just need to collect all task IDs from the result
            task_ids_to_remove = {task.task_id for task in tasks_to_remove}
            self._remove_task_ids_locked(task_ids_to_remove)

    async def get_child_task(
        self,
        task_id: Union[str, List[str]],
        is_recursive: bool = False,
    ):
        """Get child tasks

        Get all child tasks of the specified task(s).

        Args:
            task_id: Task ID, can be a single ID or a list of IDs
            is_recursive: Whether to recursively get all child tasks (including children of children)

        Returns:
            List[Task]: List of child tasks
        """
        async with self._lock:
            task_ids = [task_id] if isinstance(task_id, str) else task_id
            children_ids = set()

            for tid in task_ids:
                if tid in self._parent_to_children:
                    if is_recursive:
                        self._collect_all_children(tid, children_ids)
                    else:
                        children_ids.update(self._parent_to_children[tid])

            # Return deep copies of child task objects to prevent external modifications
            return [self.tasks[cid].model_copy(deep=True) for cid in children_ids if cid in self.tasks]

    # ==================== Task Execution Status Management ====================
    async def claim_task(self, task_id: str) -> bool:
        """Atomically claim a submitted task for execution.

        Returns ``False`` when the task no longer exists or its status changed
        before the scheduler could claim it.
        """
        async with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task.status != TaskStatus.SUBMITTED:
                return False
            task.status = TaskStatus.WORKING
            return True

    async def update_task_status_unless_terminal(
        self,
        task_id: str,
        new_status: "TaskStatus",
        error_message: Optional[str] = None,
    ) -> bool:
        """Atomically update the status unless the task already finished.

        Reads and writes under the same lock as ``update_task_status``, so a
        concurrent failure handler that stores FAILED in between cannot be
        overwritten (e.g. a task_timeout writes FAILED and its TASK_FAILED
        event may still be processing while cancel_task runs).

        Returns ``True`` when the status was written, ``False`` when the task
        is missing or already sits in a terminal status; callers must not
        rewrite a terminal outcome.
        """
        async with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task.status in _TERMINAL_TASK_STATUSES:
                return False
            task.status = new_status
            # Set error_message when status is FAILED
            if new_status == TaskStatus.FAILED:
                task.error_message = error_message or "Task execution failed"
            # Shrink only; pruning is deferred until after event publish
            # (see TaskScheduler) so completion/failure events can still
            # load the just-finished task.
            if new_status in _TERMINAL_TASK_STATUSES:
                self._shrink_terminal_payload_locked(task)
            return True

    async def update_task_status(
        self,
        task_id: Union[str, List[str]],
        new_status: "TaskStatus",
        with_children: bool = False,
        is_recursive: bool = False,
        error_message: Optional[str] = None,
    ):
        """Update task status

        Update task status and synchronously update priority index.

        Args:
            task_id: Task ID, can be a single ID or a list of IDs
            new_status: New status
            with_children: Whether to also update child task status
            is_recursive: Whether to recursively update child task status
            error_message: Error message to update
        """
        async with self._lock:
            task_ids = [task_id] if isinstance(task_id, str) else task_id
            all_task_ids = set(task_ids)

            # If need to update child tasks, collect all child task IDs
            if with_children:
                for tid in task_ids:
                    if is_recursive:
                        self._collect_all_children(tid, all_task_ids)
                    else:
                        if tid in self._parent_to_children:
                            all_task_ids.update(self._parent_to_children[tid])

            # Update status for all tasks
            for tid in all_task_ids:
                if tid in self.tasks:
                    self.tasks[tid].status = new_status
                    # Set error_message when status is FAILED
                    if new_status == TaskStatus.FAILED:
                        self.tasks[tid].error_message = error_message or "Task execution failed"
                    # Shrink only; pruning is deferred until after event publish
                    # (see TaskScheduler) so completion/failure events can still
                    # load the just-finished task.
                    if new_status in _TERMINAL_TASK_STATUSES:
                        self._shrink_terminal_payload_locked(self.tasks[tid])

        # Notify outside lock
        if new_status == TaskStatus.SUBMITTED:
            if self._on_task_submitted is not None:
                self._on_task_submitted()

    # ==================== Task Priority Management ====================
    async def set_priority(
        self,
        task_id: Union[str, List[str]],
        new_priority: Union[int, str],
        with_children: bool = False,
        is_recursive: bool = False,
    ):
        """Set task priority

        Update task priority and synchronously update priority index.

        Args:
            task_id: Task ID, can be a single ID or a list of IDs
            new_priority: New priority (integer or string representation of integer)
            with_children: Whether to also update child task priority
            is_recursive: Whether to recursively update child task priority
        """
        # Convert priority to integer
        if isinstance(new_priority, str):
            new_priority = int(new_priority)

        async with self._lock:
            task_ids = [task_id] if isinstance(task_id, str) else task_id
            all_task_ids = set(task_ids)

            # If need to update child tasks, collect all child task IDs
            if with_children:
                for tid in task_ids:
                    if is_recursive:
                        self._collect_all_children(tid, all_task_ids)
                    else:
                        if tid in self._parent_to_children:
                            all_task_ids.update(self._parent_to_children[tid])

            # Update priority for all tasks
            for tid in all_task_ids:
                if tid in self.tasks:
                    task = self.tasks[tid]
                    old_priority = task.priority

                    # Update task priority
                    task.priority = new_priority

                    # Update priority index
                    if old_priority != new_priority:
                        # Remove from old priority index
                        if old_priority in self._priority_index:
                            try:
                                self._priority_index[old_priority].remove(tid)
                            except ValueError:
                                pass
                        # Add to new priority index
                        self._priority_index[new_priority].append(tid)
