# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""TaskPlanningRail — registers todo tools on DeepAgent."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, List

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentKind
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    ToolCallInputs,
)
from openjiuwen.harness.prompts.sections.todo import (
    build_progress_reminder_user_prompt,
    build_todo_section,
)
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.schema.task import (
    ModelUsageRecord,
    TodoItem,
    TodoStatus,
)
from openjiuwen.harness.tools.todo import TodoStorageLock, TodoWriteTool
from openjiuwen.harness.workspace.workspace import WorkspaceNode

# Snapshot of the authoritative todo.json taken at each completed ReAct
# iteration. It rides in the step increment; a resumed run uses it to pull
# the file back to the last persisted step.
STEP_TODO_SNAPSHOT_KEY = "__step_todo_snapshot__"

_TODO_SNAPSHOT_STATE_KEY = "task_planning_todo_snapshot"
_UNSET = object()


class TaskPlanningRail(DeepAgentRail):
    """Rail that registers todo tools on the agent.

    After the first task-loop iteration, bridges the
    LLM-created todo list into a ``TaskPlan`` so the
    outer loop can schedule subsequent steps.

    Attributes:
        priority: Execution priority (90 = high).
    """

    priority = 90

    def __init__(
        self,
        enable_progress_repeat: bool = False,
        list_tool_call_interval: int = 20,
        model_selection: Optional[Dict[Model, str]] = None,
        inject_prompt: bool = True,
    ) -> None:
        """Initialize TaskPlanningRail.

        Args:
            enable_progress_repeat: Whether to inject periodic progress reminders.
            list_tool_call_interval: Interval (in tool calls) for progress reminders.
            model_selection: Optional mapping of Model instance to description string.
                The model's client_id (from model_client_config) is used as the model_id
                for switching. When provided, the rail switches the inner ReActAgent's
                model before each LLM call based on the in-progress task's selected_model_id.
            inject_prompt: Whether to inject the task-planning system prompt.
                Todo tool registration and model switching remain enabled when false.
        """
        super().__init__()
        self.tools = None
        self.todo_storage_lock: TodoStorageLock | None = None
        self.enable_progress_repeat = enable_progress_repeat
        self.list_tool_call_interval = list_tool_call_interval
        self.inject_prompt = inject_prompt
        self._tool_call_counts = {}
        self._todos_cache: Dict[str, List[TodoItem]] = {}
        self._todo_snapshots: Dict[str, dict[str, Any] | None] = {}
        self._todo_snapshot_dirty: set[str] = set()
        self.system_prompt_builder = None
        self._model_selection: Dict[Model, str] = model_selection or {}
        self._model_id_to_model: Dict[str, Model] = {}
        if model_selection:
            for model, desc in model_selection.items():
                if model.model_client_config and model.model_client_config.client_id:
                    self._model_id_to_model[model.model_client_config.client_id] = model
        self._usage_records: Dict[str, ModelUsageRecord] = {}
        self._default_llm: Optional[Model] = None

    def init(self, agent) -> None:
        """Register todo tools on the agent."""
        from openjiuwen.harness.deep_agent import DeepAgent
        if not (
            isinstance(agent, DeepAgent)
            and agent.deep_config
            and hasattr(agent, "ability_manager")
        ):
            return

        self.system_prompt_builder = getattr(agent, "system_prompt_builder", None)

        if not self.sys_operation:
            self.set_sys_operation(agent.deep_config.sys_operation)
        if not self.workspace:
            self.set_workspace(agent.deep_config.workspace)

        workspace_dir = str(self.workspace.get_node_path(WorkspaceNode.TODO))
        agent_id = getattr(getattr(agent, "card", None), "id", None)
        language = self.system_prompt_builder.language if self.system_prompt_builder else "cn"

        try:
            for ability in agent.ability_manager.list():
                if isinstance(ability, ToolCard) and ability.name == "todo_write":
                    tool = Runner.resource_mgr.get_tool(tool_id=ability.id)
                    if isinstance(tool, TodoWriteTool) and tool.fs is self.sys_operation.fs():
                        self.tools = [tool]
                        return
                    # A tool from another backend must not route this session to host storage.
                    agent.ability_manager.remove_ability(ability.name)
            tool = TodoWriteTool(
                workspace=workspace_dir, language=language, agent_id=agent_id, operation=self.sys_operation,
                storage_lock=self.todo_storage_lock,
            )
            agent.ability_manager.add_ability(tool.card, tool)
            self.tools = [tool]
        except Exception as exc:
            logger.warning("TaskPlanningRail: failed to add tool, error: %s", exc)

    def uninit(self, agent) -> None:
        """Remove todo tools from the agent."""
        self._todo_snapshots.clear()
        self._todo_snapshot_dirty.clear()
        try:
            if self.system_prompt_builder:
                self.system_prompt_builder.remove_section("todo")
            if self.tools and hasattr(agent, "ability_manager"):
                for tool in self.tools:
                    name = getattr(tool.card, "name", None)
                    if name:
                        agent.ability_manager.remove_ability(name)
        except Exception as exc:
            logger.warning("TaskPlanningRail: failed to remove tool, error: %s", exc)

    # -- hook methods --

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Inject task planning context and switch model if needed."""
        await self._publish_todo_snapshot(ctx)
        if self.system_prompt_builder is None:
            return

        if self.inject_prompt:
            task_planning_section = build_todo_section(
                language=self.system_prompt_builder.language,
                model_selection=self._model_selection if self._model_selection else None,
            )
            if task_planning_section is not None:
                self.system_prompt_builder.add_section(task_planning_section)
            else:
                self.system_prompt_builder.remove_section(SectionName.TODO)
        else:
            self.system_prompt_builder.remove_section(SectionName.TODO)

        if not self._model_selection:
            return

        if self._default_llm is None:
            self._default_llm = getattr(ctx.agent, "_llm", None)

        selected_model_id = await self._get_in_progress_model_id(ctx)

        if selected_model_id and selected_model_id in self._model_id_to_model:
            target_model = self._model_id_to_model[selected_model_id]
        else:
            target_model = self._default_llm

        if target_model is not None:
            ctx.agent.set_llm(target_model)
            ctx.agent.config.model_name = target_model.model_config.model_name
            logger.debug(
                "TaskPlanningRail: switched to model_id=%s", selected_model_id
            )

    async def _publish_todo_snapshot(self, ctx: AgentCallbackContext) -> None:
        """Make the current todo state available without a model-facing read tool."""
        manager = getattr(ctx.agent, "prompt_attachment_manager", None)
        tool = self._find_todo_tool()
        if manager is None or ctx.session is None or tool is None:
            return
        session_id = ctx.session.get_session_id()
        snapshot = self._todo_snapshots.get(session_id, _UNSET)
        if snapshot is _UNSET:
            persisted = self._read_persisted_snapshot(ctx.session)
            if persisted is not _UNSET and session_id not in self._todo_snapshot_dirty:
                snapshot = persisted
                self._todo_snapshots[session_id] = snapshot
            elif (
                session_id in self._todo_snapshot_dirty
                or await self._todo_file_exists(tool, session_id)
                or self._has_prior_assistant_message(ctx)
            ):
                try:
                    snapshot = await tool.load_snapshot(session_id)
                except (OSError, ValueError, TypeError) as exc:
                    logger.warning("TaskPlanningRail: failed to read todo snapshot: %s", exc)
                    return
                self._store_todo_snapshot(ctx.session, session_id, snapshot)
            else:
                snapshot = None
                self._store_todo_snapshot(ctx.session, session_id, snapshot)
        if snapshot is None:
            await manager.clear_section(session_id=session_id, section="todo_snapshot")
            return
        await manager.add_section(
            session_id=session_id,
            section="todo_snapshot",
            kind=PromptAttachmentKind.RUNTIME,
            content=json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
            priority=60,
            source="task_planning",
            content_kind="application/json",
        )

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Add progress reminder prompt after tool call.

        Every N tool calls (configurable via tool_call_interval), pushes a
        steering message about current task progress.

        Also refreshes todos cache when todo tools are called.

        Args:
            ctx: Agent callback context containing inputs and messages.
        """
        tool = self._find_todo_tool()
        if tool is None:
            return

        # Refresh todos cache when todo tools are called
        if ctx.session and isinstance(ctx.inputs, ToolCallInputs):
            tool_name = ctx.inputs.tool_name
            if tool_name == "todo_write":
                session_id = ctx.session.get_session_id()
                try:
                    todos = await tool.load_todos(session_id)
                    self._todos_cache[session_id] = todos
                except Exception:
                    logger.debug("TaskPlanningRail: after tool call refresh cache failed")
                result_snapshot = self._snapshot_from_tool_result(ctx.inputs.tool_result)
                if result_snapshot is not None:
                    self._store_todo_snapshot(ctx.session, session_id, result_snapshot)
                else:
                    self._mark_todo_snapshot_dirty(ctx.session, session_id)

        if not self.enable_progress_repeat or not ctx.session or not ctx.context:
            return

        session_id = ctx.session.get_session_id()
        if session_id not in self._tool_call_counts:
            self._tool_call_counts[session_id] = 0

        self._tool_call_counts[session_id] += 1
        if self._tool_call_counts[session_id] % self.list_tool_call_interval != 0:
            return

        try:
            todos = await tool.load_todos(session_id)
        except Exception:
            logger.debug("TaskPlanningRail: after tool call load todos failed")
            return

        if not todos:
            return

        tasks, in_progress_task = self._format_task_content(todos)
        prompt = build_progress_reminder_user_prompt(
            language=self.system_prompt_builder.language,
            tasks=tasks,
            in_progress_task=in_progress_task,
        )
        # Use steering queue to defer injection until ToolMessages are written.
        ctx.push_steering(prompt)

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        """Accumulate token usage per model_id after each LLM call."""
        use_model = getattr(ctx.agent, "_llm", None)
        if use_model is None:
            return
        model_id = use_model.model_client_config.client_id if use_model else None
        response = getattr(ctx.inputs, "response", None)
        usage = getattr(response, "usage_metadata", None)
        if usage is None:
            return

        input_tokens = getattr(usage, "input_tokens", 0)
        output_tokens = getattr(usage, "output_tokens", 0)
        if input_tokens == 0 and output_tokens == 0:
            return

        if model_id not in self._usage_records:
            self._usage_records[model_id] = ModelUsageRecord(model_id=model_id)
        self._usage_records[model_id].add(input_tokens, output_tokens)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        """Log token usage summary and clean up caches after agent invoke."""
        if self._usage_records:
            for record in self._usage_records.values():
                logger.info("TaskPlanningRail token usage: %s", record)
            self._usage_records = {}

        if ctx.session is None:
            return
        session_id = ctx.session.get_session_id()

        # Clean up todos cache
        if session_id in self._todos_cache:
            del self._todos_cache[session_id]

        # Clean up tool call counts
        if session_id in self._tool_call_counts:
            del self._tool_call_counts[session_id]

    async def after_task_iteration(self, ctx: AgentCallbackContext) -> None:
        """Sync todo list from task_plan after each iteration."""
        await self._sync_todos_from_plan(ctx)

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Align todo.json with the last persisted step before a resume."""
        if ctx.session is None:
            return
        await self._rollback_todo_for_step_resume(ctx)

    async def after_react_iteration(self, ctx: AgentCallbackContext) -> None:
        """Snapshot todo.json so an unpersisted round can be rolled back.

        Runs before the step record is written, so the snapshot lands in the
        same increment as the iteration that produced it. Only active when the
        agent persists per-iteration checkpoints.
        """
        if ctx.session is None or not self._iteration_checkpoint_enabled(ctx):
            return
        tool = self._find_todo_tool()
        if tool is None:
            return
        session_id = ctx.session.get_session_id()
        path = tool.get_file_path(session_id)
        try:
            async with tool.lock_file(path):
                snapshot = await self._read_todo_file(tool, path)
        except OSError as exc:
            logger.warning("TaskPlanningRail: todo snapshot unavailable for session %s: %s", session_id, exc)
            return
        if snapshot is None:
            logger.debug(
                "TaskPlanningRail: todo file state unknown session_id=%s", session_id
            )
            return
        exists, content = snapshot
        ctx.session.update_state({
            STEP_TODO_SNAPSHOT_KEY: {"exists": exists, "content": content}
        })

    async def _rollback_todo_for_step_resume(self, ctx: AgentCallbackContext) -> None:
        """Pull todo.json back to the last persisted step before a resume.

        The todo file is rewritten as tools run, so it can be ahead of the last
        step record that made it to disk.
        """
        peek = getattr(ctx.session, "peek_agent_step_resume", None)
        if not callable(peek) or peek() is None:
            return
        snapshot = ctx.session.get_state(STEP_TODO_SNAPSHOT_KEY)
        if not isinstance(snapshot, dict) or not snapshot.get("exists"):
            # No file was recorded at that step. There is no delete API on the
            # fs operation either, so a file created by the unpersisted round
            # stays; the rerun's todo_write replaces the whole list.
            logger.info(
                "TaskPlanningRail: step resume without a todo file snapshot; "
                "leaving todo.json untouched"
            )
            return
        tool = self._find_todo_tool()
        if tool is None:
            return
        session_id = ctx.session.get_session_id()
        content = snapshot.get("content") or ""

        try:
            await tool.restore_file(session_id, content)
        except Exception:
            logger.warning(
                "TaskPlanningRail: failed to roll back todo.json session_id=%s",
                session_id,
                exc_info=True,
            )
            return
        self._todos_cache.pop(session_id, None)
        self._mark_todo_snapshot_dirty(ctx.session, session_id)

    @staticmethod
    def _iteration_checkpoint_enabled(ctx: AgentCallbackContext) -> bool:
        """Whether the agent run persists step checkpoints (on by default)."""
        config = getattr(getattr(ctx, "agent", None), "_config", None)
        engine_config = getattr(config, "context_engine_config", None)
        if engine_config is None:
            return True
        return bool(getattr(engine_config, "enable_iteration_checkpoint", True))

    @staticmethod
    async def _read_todo_file(tool, path: str) -> Optional[tuple[bool, str]]:
        """Return ``(exists, content)``, or None when the backend cannot tell.

        Backends without snapshot support report a missing file as an error or
        as an empty successful read, so the parent directory is probed before
        concluding the file is absent.
        """
        host_missing = getattr(tool, "_host_path_missing", None)
        if host_missing is not None and host_missing(path):
            # Local backend, file never created: skip fs entirely so the fs
            # layer does not log ERROR for the normal "no todos yet" state.
            return False, ""
        content = None
        try:
            result = await tool.fs.read_file(path, mode="text")
        except Exception:
            result = None
        if result is not None and getattr(result, "code", -1) == 0 and result.data is not None:
            content = getattr(result.data, "content", "") or ""
            if content:
                return True, content

        listed = await TaskPlanningRail._probe_todo_file(tool, path)
        if listed is True:
            return True, content or ""
        if listed is False:
            return False, ""
        return None

    @staticmethod
    async def _probe_todo_file(tool, path: str) -> Optional[bool]:
        """Whether ``path`` is listed in its parent directory, or None."""
        try:
            listing = await tool.fs.list_files(os.path.dirname(path))
        except Exception:
            return None
        if getattr(listing, "code", -1) != 0 or listing.data is None:
            # A missing parent directory is the normal "no todo list yet" case.
            return False
        name = os.path.basename(path)
        items = getattr(listing.data, "list_items", None) or []
        return any(getattr(item, "name", None) == name for item in items)

    # -- internal helpers --

    async def _get_in_progress_model_id(self, ctx: AgentCallbackContext) -> Optional[str]:
        """Return selected_model_id of the current in_progress todo, or None.

        Uses cached todos if available, otherwise loads from file and caches.
        """
        if ctx.session is None:
            return None
        tool = self._find_todo_tool()
        if tool is None:
            return None
        session_id = ctx.session.get_session_id()

        todos = self._todos_cache.get(session_id)
        if todos is None:
            try:
                todos = await tool.load_todos(session_id)
                self._todos_cache[session_id] = todos
            except Exception:
                return None

        for todo in todos:
            if todo.status == TodoStatus.IN_PROGRESS:
                return todo.selected_model_id
        return None

    async def _sync_todos_from_plan(self, ctx: AgentCallbackContext) -> None:
        """Sync Todo file statuses from current TaskPlan.

        This keeps todo persistence and task-plan status aligned.
        Without this sync, a task can be marked completed in
        TaskPlan while still being ``in_progress`` in todo file,
        which later causes todo validation conflicts.
        """
        if ctx.session is None:
            return

        state = ctx.agent.load_state(ctx.session)  # type: ignore[attr-defined]
        plan = state.task_plan
        if plan is None or len(plan.tasks) == 0:
            return

        tool = self._find_todo_tool()
        if tool is None:
            return

        session_id = ctx.session.get_session_id()

        statuses = {task.id: task.status for task in plan.tasks}
        try:
            await tool.sync_statuses(session_id, statuses)
            self._todos_cache.pop(session_id, None)
            self._mark_todo_snapshot_dirty(ctx.session, session_id)
        except (OSError, ValueError) as exc:
            logger.warning("TaskPlanningRail: failed to sync todo statuses: %s", exc)

    def _find_todo_tool(self) -> TodoWriteTool | None:
        """Return the registered todo writer."""
        return self.tools[0] if self.tools else None

    @staticmethod
    def _read_persisted_snapshot(session: Any) -> Any:
        getter = getattr(session, "get_state", None)
        if not callable(getter):
            return _UNSET
        try:
            state = getter(_TODO_SNAPSHOT_STATE_KEY)
        except Exception:  # noqa: BLE001 - session state is best effort
            return _UNSET
        if isinstance(state, dict) and state.get("cached") is True:
            snapshot = state.get("snapshot")
            return snapshot if isinstance(snapshot, dict) else None
        return _UNSET

    @staticmethod
    async def _todo_file_exists(tool: Any, session_id: str) -> bool:
        """Probe the session's todo file through the tool's FS backend; unknown counts as present."""
        getter = getattr(tool, "get_file_path", None)
        if not callable(getter):
            return False
        try:
            path = getter(session_id)
        except Exception:  # noqa: BLE001 - optional storage hint
            return False
        if not isinstance(path, str) or not path:
            return False
        listed = await TaskPlanningRail._probe_todo_file(tool, path)
        return listed is not False

    @staticmethod
    def _has_prior_assistant_message(ctx: Any) -> bool:
        context = getattr(ctx, "context", None)
        getter = getattr(context, "get_messages", None)
        messages = getter() if callable(getter) else None
        if not isinstance(messages, list):
            inputs = getattr(ctx, "inputs", None)
            messages = getattr(inputs, "messages", None)
        if not isinstance(messages, list):
            return False
        for message in messages:
            role = getattr(message, "role", None)
            if role is None and isinstance(message, dict):
                role = message.get("role")
            if isinstance(role, str) and role.lower() == "assistant":
                return True
        return False

    @staticmethod
    def _write_snapshot_state(session: Any, payload: dict[str, Any]) -> None:
        update = getattr(session, "update_state", None)
        if not callable(update):
            return
        try:
            update({_TODO_SNAPSHOT_STATE_KEY: payload})
        except Exception:  # noqa: BLE001 - session state is best effort
            logger.debug("TaskPlanningRail: failed to persist todo snapshot state")

    def _store_todo_snapshot(self, session: Any, session_id: str, snapshot: dict[str, Any] | None) -> None:
        self._todo_snapshots[session_id] = snapshot
        self._todo_snapshot_dirty.discard(session_id)
        self._write_snapshot_state(session, {"cached": True, "snapshot": snapshot})

    def _mark_todo_snapshot_dirty(self, session: Any, session_id: str) -> None:
        self._todo_snapshots.pop(session_id, None)
        self._todo_snapshot_dirty.add(session_id)
        self._write_snapshot_state(session, {"cached": False})

    @staticmethod
    def _snapshot_from_tool_result(result: Any) -> dict[str, Any] | None:
        if result is not None and not isinstance(result, dict):
            result = getattr(result, "data", None)
        if not isinstance(result, dict):
            return None
        raw_todos = result.get("todos")
        revision = result.get("revision")
        if not isinstance(raw_todos, list) or not isinstance(revision, str) or not revision:
            return None
        todos: list[dict[str, str]] = []
        for item in raw_todos:
            if isinstance(item, dict):
                todo_id = item.get("id")
                content = item.get("content")
                status = item.get("status")
            else:
                todo_id = getattr(item, "id", None)
                content = getattr(item, "content", None)
                status = getattr(item, "status", None)
            status_value = getattr(status, "value", status)
            if not isinstance(todo_id, str) or not isinstance(content, str) or not isinstance(status_value, str):
                return None
            todos.append({"id": todo_id, "content": content, "status": status_value})
        return {"revision": revision, "todos": todos}

    def _format_task_content(self, todos: List[TodoItem]):
        """Format todos into a readable task content string.

        Args:
            todos: List of TodoItem objects to format.

        Returns:
            A tuple of (tasks, in_progress_task) where:
            - tasks: String showing all tasks with id, status, and content
            - in_progress_task: String content of the currently executing task (empty if none)
        """
        todos_str = []
        in_progress_str = ""
        for todo in todos:
            if todo.status == TodoStatus.IN_PROGRESS:
                in_progress_str = todo.content
            line = f"id: {todo.id} |status: {todo.status} |content: {todo.content}"
            todos_str.append(line)

        return "\n".join(todos_str), in_progress_str


__all__ = [
    "TaskPlanningRail",
]
