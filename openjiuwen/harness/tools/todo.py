# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Session todo storage and whole-list replacement tool."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, AsyncIterator, Literal
from uuid import NAMESPACE_URL, uuid5

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.tool import Input, Output, Tool
from openjiuwen.core.sys_operation import OperationMode, SysOperation, SysOperationCard
from openjiuwen.core.sys_operation.result.fs_operation_result import WriteFileResult
from openjiuwen.harness.prompts.tools import build_tool_card
from openjiuwen.harness.schema.task import TodoItem, TodoStatus

_WRITABLE_FIELDS = frozenset({"id", "content", "status", "description", "selected_model_id"})
_ACTIVE_STATUSES = frozenset({TodoStatus.PENDING, TodoStatus.IN_PROGRESS})
TodoStorageLock = Callable[[str], AbstractAsyncContextManager[None]]


class TodoWriteTool(Tool):
    """Replace a session's full ordered todo list using its latest revision."""

    def __init__(
        self, workspace: str | Path, language: str = "cn", agent_id: str | None = None,
        *, operation: SysOperation | None = None, storage_lock: TodoStorageLock | None = None,
    ) -> None:
        super().__init__(build_tool_card("todo_write", "TodoWriteTool", language, agent_id=agent_id))
        self.operation = operation if operation is not None else SysOperation(SysOperationCard(id="todo-local"))
        self.fs = self.operation.fs()
        supports_conditional_write = getattr(self.fs, "supports_conditional_write", False) is True
        self._storage_lock = None if supports_conditional_write else storage_lock
        if not supports_conditional_write and (
            self.operation.mode != OperationMode.SANDBOX or self._storage_lock is None
        ):
            raise ValueError("Todo storage requires a filesystem backend with atomic conditional writes")
        path_type = PurePosixPath if self.operation.mode == OperationMode.SANDBOX else Path
        self.workspace = (
            path_type(str(workspace).replace("\\", "/")) if path_type is PurePosixPath else path_type(workspace)
        )
        self.language = language

    def _path(self, session_id: str) -> str:
        if not isinstance(session_id, str) or not session_id or PureWindowsPath(session_id).drive:
            raise ValueError("Invalid todo session ID")
        session_path = PurePosixPath(session_id.replace("\\", "/"))
        if session_path.is_absolute() or not session_path.parts or ".." in session_path.parts:
            raise ValueError("Invalid todo session ID")
        return str(self.workspace.joinpath(*session_path.parts, "todo.json"))

    def get_file_path(self, session_id: str) -> str:
        """Expose the todo file path to step-resume coordination helpers."""
        return self._path(session_id)

    def lock_file(self, path: str) -> AbstractAsyncContextManager[None]:
        """Use the host's shared lock when the sandbox cannot conditionally write."""
        return self._storage_lock(path) if self._storage_lock is not None else nullcontext()

    def _host_path_missing(self, path: str) -> bool:
        """Authoritative host-side miss check for the local backend.

        The local FS backend emits an ERROR sys_operation event for every
        failed read, and a session's ``todo.json`` is only created lazily on
        the first write. Probing a never-created file through ``fs.read_file``
        therefore floods logs with ERROR entries for the normal "no todos
        yet" state. For the local backend with an absolute host path, consult
        the host filesystem first and skip fs entirely. Sandbox backends use
        virtual paths the host cannot stat and keep the fs-probe behavior.
        """
        if self.operation is None or self.operation.mode == OperationMode.SANDBOX:
            return False
        if not path or not os.path.isabs(path):
            return False
        try:
            os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            # A failed stat (EACCES on a parent, ELOOP, ENAMETOOLONG, IO error)
            # does not prove the file is absent. Fall back to the fs probe so the
            # real failure keeps its ERROR semantics instead of being reported as
            # "no todos yet".
            return False
        return False

    async def _read(self, path: str) -> tuple[list[TodoItem], str | None]:
        if self._host_path_missing(path):
            return [], None
        try:
            result = await self.fs.read_file(path, mode="bytes")
        except FileNotFoundError:
            return [], None
        if result.code != StatusCode.SUCCESS.code:
            # Existing FS backends report missing files through their error message.
            message = str(result.message).lower()
            missing_file_markers = (
                "file not found:", "file does not exist:", "no such file or directory", "[winerror 2]",
            )
            for marker in missing_file_markers:
                if marker in message:
                    return [], None
            raise OSError(f"Failed to read todo storage: {result.message}")
        if result.data is None:
            raise OSError("Todo storage returned no file content")
        data = result.data.content
        if isinstance(data, str):
            data = data.encode("utf-8")
        if not isinstance(data, bytes):
            raise OSError("Todo storage returned invalid file content")
        records = json.loads(data)
        if not isinstance(records, list):
            raise ValueError("Invalid persisted todo list")
        todos = []
        session_name = PurePosixPath(path.replace("\\", "/")).parent.name
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                raise ValueError("Invalid persisted todo item")
            if not record.get("id"):
                record = {**record, "id": str(uuid5(NAMESPACE_URL, f"{session_name}/todo/{index}"))}
            todos.append(TodoItem.from_dict(record))
        return todos, hashlib.sha256(data).hexdigest()

    async def _write(
        self, path: str, content: str | bytes, *,
        mode: Literal["text", "bytes"], options: dict[str, str | bool] | None = None,
    ) -> WriteFileResult:
        write = self.fs.write_file(path, content, mode=mode, prepend_newline=False, options=options)
        if self._storage_lock is None:
            return await write

        # A cancelled caller may leave a sandbox request running. Hold the
        # lock until the in-flight write settles.
        pending = asyncio.gather(write, return_exceptions=True)
        try:
            (result,) = await asyncio.shield(pending)
        except asyncio.CancelledError:
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    continue
            raise
        if isinstance(result, BaseException):
            raise result
        return result

    async def _save(self, path: str, todos: list[TodoItem], revision: str | None) -> str | None:
        data = json.dumps([todo.to_dict() for todo in todos], ensure_ascii=False, indent=2).encode("utf-8")
        condition = None
        if self._storage_lock is None:
            condition = {"create_if_absent": True} if revision is None else {"expected_content_sha256": revision}
        result = await self._write(path, data, mode="bytes", options=condition)
        if result.code == StatusCode.SYS_OPERATION_FILE_VERSION_CONFLICT.code:
            return None
        if result.code != StatusCode.SUCCESS.code:
            raise OSError(f"Failed to save todo storage: {result.message}")
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _snapshot(todos: list[TodoItem], revision: str | None) -> dict[str, Any]:
        return {
            "revision": revision,
            "todos": [{"id": todo.id, "content": todo.content, "status": todo.status.value} for todo in todos],
        }

    async def load_todos(self, session_id: str) -> list[TodoItem]:
        """Read persisted items, including metadata used by the task loop."""
        path = self._path(session_id)
        async with self.lock_file(path):
            todos, _ = await self._read(path)
        return todos

    async def load_snapshot(self, session_id: str) -> dict[str, Any] | None:
        """Read the complete model-visible list and the version of that exact list."""
        path = self._path(session_id)
        async with self.lock_file(path):
            todos, revision = await self._read(path)
        return self._snapshot(todos, revision) if revision is not None else None

    async def restore_file(self, session_id: str, content: str) -> None:
        """Restore the raw checkpoint snapshot while protecting its write."""
        path = self._path(session_id)
        async with self.lock_file(path):
            try:
                current = await self.fs.read_file(path, mode="text")
            except Exception:
                current = None
            if current is not None and current.code == StatusCode.SUCCESS.code and current.data is not None:
                if current.data.content == content:
                    return
            result = await self._write(path, content, mode="text")
            if result.code != StatusCode.SUCCESS.code:
                raise OSError(f"Failed to restore todo storage: {result.message}")

    @staticmethod
    def _build_todos(items: list[dict[str, Any]], current: list[TodoItem]) -> list[TodoItem]:
        existing = {todo.id: todo for todo in current}
        todos = []
        seen = set()
        in_progress = 0
        for item in items:
            if not isinstance(item, dict) or item.keys() - _WRITABLE_FIELDS:
                raise ValueError("Invalid todo fields")
            todo_id = item.get("id")
            content = item.get("content")
            if not isinstance(todo_id, str) or not todo_id.strip() or todo_id in seen:
                raise ValueError("Each todo needs a unique nonempty id")
            if not isinstance(content, str) or not content.strip():
                raise ValueError(f"Todo {todo_id} needs nonempty content")
            status = TodoStatus(item.get("status"))
            in_progress += status == TodoStatus.IN_PROGRESS
            if in_progress > 1:
                raise ValueError("At most one todo can be in_progress")
            previous = existing.get(todo_id)
            data = previous.to_dict() if previous else {"activeForm": content}
            todos.append(TodoItem.model_validate({**data, **item}))
            seen.add(todo_id)
        for todo in todos:
            if set(todo.depends_on) - seen:
                raise ValueError(f"Todo {todo.id} references a missing dependency")
        return todos


    def _conflict(self, todos: list[TodoItem], revision: str | None) -> dict[str, Any]:
        message = (
            "待办版本已变化。请在此最新列表上合并修改后重试。"
            if self.language != "en"
            else "The todo list changed. Merge your changes into this latest list and retry."
        )
        return {"conflict": True, "message": message, **self._snapshot(todos, revision)}

    async def _replace(self, path: str, items: list[dict[str, Any]], revision: str | None) -> dict[str, Any]:
        current, latest = await self._read(path)
        if revision != latest:
            return self._conflict(current, latest)
        todos = self._build_todos(items, current)
        saved_revision = await self._save(path, todos, latest)
        if saved_revision is None:
            current, latest = await self._read(path)
            return self._conflict(current, latest)
        return self._snapshot(todos, saved_revision)

    async def _update_statuses(self, path: str, statuses: dict[str, TodoStatus] | None) -> list[TodoItem]:
        for _ in range(8):
            todos, revision = await self._read(path)
            changed = False
            for todo in todos:
                if statuses is None:
                    target = TodoStatus.CANCELLED if todo.status in _ACTIVE_STATUSES else todo.status
                else:
                    target = statuses.get(todo.id, todo.status)
                if target != todo.status:
                    todo.status = target
                    changed = True
            if not changed or await self._save(path, todos, revision) is not None:
                return todos
        raise OSError("Todo storage changed repeatedly while synchronizing statuses; retry later")

    async def sync_statuses(self, session_id: str, statuses: dict[str, TodoStatus]) -> list[TodoItem]:
        """Merge task-loop statuses into the latest stored list."""
        path = self._path(session_id)
        async with self.lock_file(path):
            return await self._update_statuses(path, statuses)

    async def cancel_pending(self, session_id: str) -> list[TodoItem]:
        """Cancel active todos without changing completed or already cancelled items."""
        path = self._path(session_id)
        async with self.lock_file(path):
            return await self._update_statuses(path, None)

    async def invoke(self, inputs: Input, **kwargs) -> Output:
        session = kwargs.get("session")
        if session is None or not session.get_session_id():
            raise build_error(StatusCode.TOOL_TODOS_INVOKE_FAILED, reason="Session ID is required")

        items = inputs.get("todos")
        revision = inputs.get("revision")
        if inputs.keys() - {"todos", "revision"} or not isinstance(items, list):
            raise build_error(StatusCode.TOOL_TODOS_VALIDATION_INVALID, reason="Provide the complete todos list")
        if revision is not None and not isinstance(revision, str):
            raise build_error(StatusCode.TOOL_TODOS_VALIDATION_INVALID, reason="Provide a valid revision")
        if revision == "":
            revision = None
        try:
            path = self._path(session.get_session_id())
            async with self.lock_file(path):
                return await self._replace(path, items, revision)
        except ValueError as exc:
            raise build_error(StatusCode.TOOL_TODOS_VALIDATION_INVALID, reason=str(exc)) from exc
        except OSError as exc:
            raise build_error(StatusCode.TOOL_TODOS_SAVE_FAILED, reason=str(exc)) from exc

    def render_for_llm(self, output: dict[str, Any]) -> str:
        return json.dumps(output, ensure_ascii=False, separators=(",", ":"))

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        raise build_error(StatusCode.TOOL_STREAM_NOT_SUPPORTED, card=self._card)
