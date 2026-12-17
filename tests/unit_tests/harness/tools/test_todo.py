# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import unittest
import uuid

from openjiuwen.harness.schema.task import TodoItem, TodoStatus

import asyncio
import json
import hashlib
from types import SimpleNamespace
import pytest
import pytest_asyncio
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.tools import TodoWriteTool


class TestTodoItem(unittest.TestCase):
    """Test core functionality of TodoItem data class."""

    def setUp(self):
        self.test_content = "Test task content"
        self.test_active_form = "Executing test task"

    def test_todo_item_create(self):
        """TodoItem sets content, activeForm, status correctly."""
        todo = TodoItem(
            id="test_task",
            content=self.test_content,
            activeForm=self.test_active_form,
        )
        self.assertEqual(todo.content, self.test_content)
        self.assertEqual(todo.activeForm, self.test_active_form)
        self.assertEqual(todo.status, TodoStatus.PENDING)
        self.assertIsNone(todo.selected_model_id)

    def test_todo_item_to_dict(self):
        """TodoItem.to_dict includes all fields."""
        todo = TodoItem(
            id="test_task",
            content=self.test_content,
            activeForm=self.test_active_form,
        )
        d = todo.to_dict()
        self.assertEqual(d["content"], self.test_content)
        self.assertEqual(d["activeForm"], self.test_active_form)
        self.assertEqual(d["status"], TodoStatus.PENDING.value)
        self.assertEqual(d["id"], todo.id)

    def test_todo_item_from_dict(self):
        """TodoItem.from_dict reconstructs the item correctly."""
        test_id = str(uuid.uuid4())
        todo_dict = {
            "id": test_id,
            "content": self.test_content,
            "activeForm": self.test_active_form,
            "description": "",
            "status": TodoStatus.IN_PROGRESS.value,
            "depends_on": [],
            "result_summary": None,
            "meta_data": None,
            "selected_model_id": "fast",
        }
        todo = TodoItem.from_dict(todo_dict)
        self.assertEqual(todo.id, test_id)
        self.assertEqual(todo.content, self.test_content)
        self.assertEqual(todo.status, TodoStatus.IN_PROGRESS)
        self.assertEqual(todo.selected_model_id, "fast")

    def test_todo_item_create_with_model_id(self):
        """TodoItem stores selected_model_id."""
        todo = TodoItem(id="test_task", content="task", selected_model_id="smart")
        self.assertEqual(todo.selected_model_id, "smart")


def _session(session_id="session"):
    return SimpleNamespace(get_session_id=lambda: session_id)


def _todo(todo_id="verify", status="pending", **kwargs):
    return {"id": todo_id, "content": f"Task {todo_id}", "status": status, "description": "Check output", **kwargs}


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_exists", [False, True], ids=["missing-workspace", "existing-workspace"])
async def test_todo_write_first_write_creates_missing_session_directory(tmp_path, workspace_exists):
    workspace = tmp_path / "workspace" / "todos"
    if workspace_exists:
        workspace.mkdir(parents=True)
    session_id = "brand-new-session"
    path = workspace / session_id / "todo.json"
    tool = TodoWriteTool(workspace=workspace, language="en")

    assert workspace.exists() is workspace_exists
    assert not path.parent.exists()
    assert not path.exists()
    assert await tool.load_snapshot(session_id) is None
    assert not path.parent.exists()

    result = await tool.invoke({"todos": [_todo()]}, session=_session(session_id))

    assert not result.get("conflict")
    assert result["revision"]
    assert result["todos"] == [{"id": "verify", "content": "Task verify", "status": "pending"}]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved[0]["id"] == "verify"
    assert saved[0]["content"] == "Task verify"
    assert saved[0]["status"] == "pending"
    assert await tool.load_snapshot(session_id) == result


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
@pytest.mark.parametrize("initial_todos", [[_todo(status="in_progress")], []], ids=["populated", "empty"])
async def test_todo_write_empty_revision_only_creates_a_missing_list(tmp_path, initial_todos):
    tool = TodoWriteTool(workspace=tmp_path)
    created = await tool.invoke({"todos": initial_todos, "revision": ""}, session=_session())
    assert not created.get("conflict")
    expected = [{"id": "verify", "content": "Task verify", "status": "in_progress"}] if initial_todos else []
    assert created["todos"] == expected
    assert created["revision"] == hashlib.sha256((tmp_path / "session" / "todo.json").read_bytes()).hexdigest()

    conflict = await tool.invoke({"todos": [_todo("other")], "revision": ""}, session=_session())
    assert conflict["conflict"]
    assert conflict["revision"] == created["revision"]
    assert conflict["todos"] == expected
    assert await tool.load_snapshot("session") == created


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_todo_write_reopens_legacy_plan_and_preserves_metadata(tmp_path):
    path = tmp_path / "session" / "todo.json"
    path.parent.mkdir()
    path.write_text(json.dumps([_todo(activeForm="Verifying", description="Details",
                                      selected_model_id="fast", meta_data={"source": "existing"})]))
    tool = TodoWriteTool(workspace=tmp_path, language="en")
    snapshot = await tool.load_snapshot("session")

    result = await tool.invoke(
        {"todos": [_todo(status="completed", description=""), _todo("next")], "revision": snapshot["revision"]},
        session=_session(),
    )

    saved = await tool.load_todos("session")
    assert [todo.id for todo in saved] == ["verify", "next"]
    assert saved[0].status.value == "completed"
    assert saved[0].activeForm == "Verifying"
    assert saved[0].description == "Details"
    assert saved[0].meta_data == {"source": "existing"}
    assert saved[0].selected_model_id == "fast"
    assert result["revision"] != snapshot["revision"]


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_todo_write_only_one_concurrent_update_can_use_a_revision(tmp_path):
    first = TodoWriteTool(workspace=tmp_path)
    second = TodoWriteTool(workspace=tmp_path)
    start = await first.invoke({"todos": [_todo()]}, session=_session())

    results = await asyncio.gather(
        first.invoke({"todos": [_todo("one")], "revision": start["revision"]}, session=_session()),
        second.invoke({"todos": [_todo("two")], "revision": start["revision"]}, session=_session()),
    )
    conflict = next(result for result in results if result.get("conflict"))
    current = await first.load_snapshot("session")
    assert sum(bool(result.get("conflict")) for result in results) == 1
    assert conflict["revision"] == current["revision"]
    assert conflict["todos"] == current["todos"]


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_todo_write_clear_requires_latest_revision(tmp_path):
    tool = TodoWriteTool(workspace=tmp_path)
    created = await tool.invoke({"todos": [_todo()]}, session=_session())
    conflict = await tool.invoke({"todos": []}, session=_session())
    assert conflict["conflict"]
    assert (await tool.load_todos("session"))[0].id == "verify"

    cleared = await tool.invoke({"todos": [], "revision": created["revision"]}, session=_session())
    assert cleared["todos"] == []
    assert (await tool.load_snapshot("session"))["revision"] == cleared["revision"]
    assert cleared["revision"] != created["revision"]


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_cancel_updates_version_without_replacing_completed_todos(tmp_path):
    tool = TodoWriteTool(workspace=tmp_path)
    created = await tool.invoke(
        {"todos": [_todo("done", status="completed"), _todo("active", status="in_progress")]},
        session=_session(),
    )
    cancelled = await TodoWriteTool(workspace=tmp_path).cancel_pending("session")
    assert [todo.status.value for todo in cancelled] == ["completed", "cancelled"]
    assert (await tool.load_snapshot("session"))["revision"] != created["revision"]


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
@pytest.mark.parametrize("items", [
    [_todo(), _todo()],
    [_todo(status="in_progress"), _todo("another", status="in_progress")],
    [_todo(status="unknown")],
])
async def test_todo_write_rejects_invalid_list_without_saving(tmp_path, items):
    tool = TodoWriteTool(workspace=tmp_path)
    with pytest.raises(BaseError):
        await tool.invoke({"todos": items}, session=_session())
    assert (await tool.load_snapshot("session")) is None


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.parametrize("language", ["cn", "en"])
def test_todo_write_schema_exposes_shared_optional_model_selection(tmp_path, language):
    schema = TodoWriteTool(workspace=tmp_path, language=language).card.input_params
    assert set(schema["properties"]) == {"todos", "revision"}
    assert schema["required"] == ["todos"]
    item = schema["properties"]["todos"]["items"]
    assert set(item["required"]) == {"id", "content", "status", "description"}
    assert item["properties"]["selected_model_id"]["type"] == "string"

@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_failed_atomic_replace_keeps_existing_plan(tmp_path, monkeypatch):
    tool = TodoWriteTool(workspace=tmp_path)
    before = await tool.invoke({"todos": [_todo()]}, session=_session())

    def fail_replace(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr("openjiuwen.core.sys_operation.local.fs_operation.os.replace", fail_replace)
    with pytest.raises(BaseError, match="replace failed"):
        await tool.invoke({"todos": [], "revision": before["revision"]}, session=_session())

    assert await tool.load_snapshot("session") == before
    assert {path.name for path in (tmp_path / "session").iterdir()} - {"todo.lock"} == {"todo.json"}


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_todo_write_keeps_valid_dependencies_and_rejects_dangling_ids(tmp_path):
    path = tmp_path / "session" / "todo.json"
    path.parent.mkdir()
    path.write_text(json.dumps([_todo("source"), _todo("target", depends_on=["source"])]))
    tool = TodoWriteTool(workspace=tmp_path)
    before = await tool.load_snapshot("session")
    with pytest.raises(BaseError, match="missing dependency"):
        await tool.invoke({"todos": [_todo("target")], "revision": before["revision"]}, session=_session())
    assert await tool.load_snapshot("session") == before


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.parametrize(("language", "rules", "list_rules", "model_rule"), [
    (
        "cn",
        ("多步", "简单单步", "开始前", "可验证的里程碑", "首次提交", "最多一项", "验证后", "同一次整表提交"),
        ("完整有序列表", "原 ID", "省略已有 ID 即删除", "[]"),
        "省略时保留",
    ),
    (
        "en",
        ("multi-step", "simple single-step", "before starting", "verifiable milestones", "after verification",
         "first write", "at most one", "one full-list write"),
        ("full ordered list", "original IDs", "Omitting an existing ID deletes", "[]"),
        "Omitting preserves",
    ),
])
def test_todo_card_explains_when_to_plan_and_how_to_replace_safely(
    tmp_path, language, rules, list_rules, model_rule,
):
    card = TodoWriteTool(workspace=tmp_path, language=language).card
    for rule in rules:
        assert rule.casefold() in card.description.casefold()
    properties = card.input_params["properties"]
    for rule in list_rules:
        assert rule.casefold() in properties["todos"]["description"].casefold()
    for rule in ("todo_snapshot", "conflict=true", '""', "null"):
        assert rule in properties["revision"]["description"]
    item_fields = properties["todos"]["items"]["properties"]
    assert model_rule in item_fields["selected_model_id"]["description"]
    for status in item_fields["status"]["enum"]:
        assert status in item_fields["status"]["description"]


@pytest_asyncio.fixture
async def close_todo_storage_locks():
    yield
    from openjiuwen.core.sys_operation.local._rw_lock_manager import ReadWriteLockManager
    await ReadWriteLockManager.stop()


class _SandboxTodoGateway:
    """An isolated gateway test double implementing atomic provider-side CAS."""

    def __init__(self):
        self.files = {}
        self.calls = []
        self.lock = asyncio.Lock()
        self.read_error = None
        self.write_error = None
        self.concurrent_item = None
        self.allow_unconditional = False

    async def invoke(self, op_type, method, **params):
        assert op_type == "fs"
        self.calls.append((method, params))
        path = params["path"]
        assert path.startswith("/sandbox/todos/")
        async with self.lock:
            if method == "read_file":
                if self.read_error:
                    return {"code": 199000, "message": self.read_error}
                if path not in self.files:
                    return {"code": 199000, "message": f"File not found: {path}"}
                return {"code": 0, "message": "ok", "data": {
                    "path": path, "mode": "bytes", "content": self.files[path],
                }}
            assert method == "write_file"
            if self.write_error:
                return {"code": 199000, "message": self.write_error}
            if self.concurrent_item is not None:
                items = json.loads(self.files[path])
                items.append(self.concurrent_item)
                self.files[path] = json.dumps(items, ensure_ascii=False).encode("utf-8")
                self.concurrent_item = None
            condition = params["options"]
            current = self.files.get(path)
            if condition is None:
                assert self.allow_unconditional
                conflict = False
            elif condition.get("create_if_absent"):
                conflict = current is not None
            else:
                assert "expected_content_sha256" in condition
                conflict = (
                    current is None or hashlib.sha256(current).hexdigest() != condition["expected_content_sha256"]
                )
            if conflict:
                from openjiuwen.core.common.exception.codes import StatusCode
                return {"code": StatusCode.SYS_OPERATION_FILE_VERSION_CONFLICT.code, "message": "version conflict"}
            assert params["mode"] == "bytes" and params["prepend_newline"] is False
            self.files[path] = params["content"]
            return {"code": 0, "message": "ok", "data": {
                "path": path, "mode": "bytes", "size": len(params["content"]),
            }}


@pytest.fixture
def sandbox_todo_store(monkeypatch):
    from openjiuwen.core.sys_operation import OperationMode, SysOperation, SysOperationCard
    from openjiuwen.core.sys_operation.config import SandboxGatewayConfig
    from openjiuwen.harness.tools import todo as module

    operation = SysOperation(SysOperationCard(
        id="todo-sandbox-test", mode=OperationMode.SANDBOX,
        gateway_config=SandboxGatewayConfig(
            launcher_config={"launcher_type": "pre_deploy", "base_url": "http://sandbox.invalid"},
            supports_conditional_write=True,
        ),
    ))
    gateway = _SandboxTodoGateway()
    operation.fs()._gateway_client = gateway

    def forbid_host_path(*_args, **_kwargs):
        raise AssertionError("Sandbox Todo must not resolve a path on the host")

    monkeypatch.setattr(module, "Path", forbid_host_path)
    tool = TodoWriteTool(workspace="/sandbox/todos", language="en", operation=operation)
    return tool, operation, gateway


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_sandbox_todo_first_write_update_and_reopen_use_the_gateway(sandbox_todo_store):
    tool, operation, gateway = sandbox_todo_store
    assert gateway.files == {}
    assert await tool.load_snapshot("session") is None
    created = await tool.invoke({"todos": [_todo()]}, session=_session())
    reopened = TodoWriteTool("/sandbox/todos", operation=operation)
    assert await reopened.load_snapshot("session") == created
    updated = await reopened.invoke({"todos": [_todo(status="completed")], "revision": created["revision"]},
                                    session=_session())
    assert updated["todos"][0]["status"] == "completed"
    path = "/sandbox/todos/session/todo.json"
    assert updated["revision"] == hashlib.sha256(gateway.files[path]).hexdigest()
    writes = [params for method, params in gateway.calls if method == "write_file"]
    assert writes[0]["options"] == {"create_if_absent": True}
    assert writes[1]["options"] == {"expected_content_sha256": created["revision"]}


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_sandbox_todo_conflicts_do_not_overwrite_the_winner(sandbox_todo_store):
    tool, operation, _gateway = sandbox_todo_store
    other = TodoWriteTool("/sandbox/todos", operation=operation)
    results = await asyncio.gather(
        tool.invoke({"todos": [_todo("first")]}, session=_session()),
        other.invoke({"todos": [_todo("second")]}, session=_session()),
    )
    assert sum(bool(result.get("conflict")) for result in results) == 1
    snapshot = await tool.load_snapshot("session")
    conflict = next(result for result in results if result.get("conflict"))
    assert conflict["revision"] == snapshot["revision"]
    assert conflict["todos"] == snapshot["todos"]


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_sandbox_status_sync_retries_on_conflict_and_preserves_new_items(sandbox_todo_store):
    from openjiuwen.harness.schema.task import TodoStatus
    tool, _operation, gateway = sandbox_todo_store
    await tool.invoke({"todos": [_todo()]}, session=_session())
    gateway.concurrent_item = _todo("concurrent")
    await tool.sync_statuses("session", {"verify": TodoStatus.COMPLETED})
    snapshot = await tool.load_snapshot("session")
    assert [(item["id"], item["status"]) for item in snapshot["todos"]] == [
        ("verify", "completed"), ("concurrent", "pending"),
    ]
    await tool.cancel_pending("session")
    assert [item.status.value for item in await tool.load_todos("session")] == ["completed", "cancelled"]


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_sandbox_storage_errors_are_not_treated_as_missing_files(sandbox_todo_store):
    tool, _operation, gateway = sandbox_todo_store
    gateway.read_error = "Permission denied"
    with pytest.raises(OSError, match="Permission denied"):
        await tool.load_snapshot("session")
    assert not any(method == "write_file" for method, _params in gateway.calls)
    gateway.read_error = None
    before = await tool.invoke({"todos": [_todo()]}, session=_session())
    gateway.write_error = "Storage unavailable"
    with pytest.raises(BaseError, match="Storage unavailable"):
        await tool.invoke({"todos": [], "revision": before["revision"]}, session=_session())
    assert await tool.load_snapshot("session") == before


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.parametrize("session_id", ["../escape", "/absolute", "C:/outside", "", "."])
def test_sandbox_todo_rejects_escaping_session_paths(sandbox_todo_store, session_id):
    tool, _operation, gateway = sandbox_todo_store
    with pytest.raises(ValueError, match="Invalid todo session ID"):
        tool._path(session_id)
    assert gateway.calls == []


@pytest.mark.usefixtures("close_todo_storage_locks")
def test_todo_rejects_backends_without_atomic_conditional_writes(sandbox_todo_store):
    _tool, operation, gateway = sandbox_todo_store
    operation.fs().supports_conditional_write = False
    with pytest.raises(ValueError, match="atomic conditional writes"):
        TodoWriteTool("/sandbox/todos", operation=operation)
    assert gateway.files == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("revision_args", [{}, {"revision": ""}], ids=["omitted", "empty"])
async def test_sandbox_todo_serializes_whole_updates_with_host_lock(sandbox_todo_store, revision_args):
    _, operation, gateway = sandbox_todo_store
    operation.fs().supports_conditional_write = False
    gateway.allow_unconditional = True
    lock = asyncio.Lock()
    first = TodoWriteTool("/sandbox/todos", operation=operation, storage_lock=lambda _path: lock)
    second = TodoWriteTool("/sandbox/todos", operation=operation, storage_lock=lambda _path: lock)

    created = await first.invoke({"todos": [_todo()]} | revision_args, session=_session())
    assert not created.get("conflict")
    revision = created["revision"]
    variants = [dict(_todo(), content="first update"), dict(_todo(), content="second update")]
    results = await asyncio.gather(
        first.invoke({"todos": [variants[0]], "revision": revision}, session=_session()),
        second.invoke({"todos": [variants[1]], "revision": revision}, session=_session()),
    )

    winner, = [result for result in results if not result.get("conflict")]
    conflict, = [result for result in results if result.get("conflict")]
    assert conflict["revision"] == winner["revision"]
    assert await second.load_snapshot(_session().get_session_id()) == winner
    writes = [request for method, request in gateway.calls if method == "write_file"]
    assert len(writes) == 2
    assert all(request["options"] is None for request in writes)


@pytest.mark.asyncio
async def test_sandbox_todo_holds_host_lock_until_cancelled_write_finishes(sandbox_todo_store, monkeypatch):
    _, operation, gateway = sandbox_todo_store
    operation.fs().supports_conditional_write = False
    gateway.allow_unconditional = True
    lock = asyncio.Lock()
    tool = TodoWriteTool("/sandbox/todos", operation=operation, storage_lock=lambda _path: lock)
    write_started = asyncio.Event()
    allow_write = asyncio.Event()
    invoke = gateway.invoke

    async def slow_gateway(op_type, method, **params):
        if method == "write_file":
            write_started.set()
            await allow_write.wait()
        return await invoke(op_type, method, **params)

    monkeypatch.setattr(gateway, "invoke", slow_gateway)
    writer = asyncio.create_task(tool.invoke({"todos": [_todo()]}, session=_session()))
    await asyncio.wait_for(write_started.wait(), timeout=1)
    writer.cancel()
    await asyncio.sleep(0)
    try:
        assert lock.locked()
        assert not writer.done()
    finally:
        allow_write.set()
        with pytest.raises(asyncio.CancelledError):
            await writer

    assert not lock.locked()
    assert await tool.load_snapshot(_session().get_session_id()) is not None


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_todo_honors_local_sys_operation_path_restrictions(tmp_path):
    from openjiuwen.core.sys_operation import SysOperation, SysOperationCard
    from openjiuwen.core.sys_operation.config import LocalWorkConfig
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    operation = SysOperation(SysOperationCard(id="restricted-todo", work_config=LocalWorkConfig(
        sandbox_root=[str(allowed)], restrict_to_sandbox=True,
    )))
    outside = tmp_path / "outside"
    tool = TodoWriteTool(outside, operation=operation)
    with pytest.raises(BaseError):
        await tool.invoke({"todos": [_todo()]}, session=_session())
    assert not outside.exists()


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_sandbox_task_planning_registration_snapshot_and_status_sync(sandbox_todo_store):
    from unittest.mock import AsyncMock
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.rails.task_planning_rail import TaskPlanningRail
    from openjiuwen.harness.schema.config import DeepAgentConfig
    from openjiuwen.harness.schema.state import DeepAgentState
    from openjiuwen.harness.schema.task import TaskPlan, TodoItem, TodoStatus
    from openjiuwen.harness.workspace.workspace import Workspace

    _tool, operation, gateway = sandbox_todo_store
    agent = DeepAgent(AgentCard(id="sandbox-todo-rail", name="sandbox-todo-rail"))
    agent.configure(DeepAgentConfig(
        sys_operation=operation,
        workspace=Workspace(root_path="/sandbox", directories=[{"name": "todo", "path": "todos"}]),
    ))
    rail = TaskPlanningRail()
    rail.init(agent)
    tool = rail._find_todo_tool()
    assert tool is not None and tool.fs is operation.fs()
    manager = SimpleNamespace(add_section=AsyncMock(), clear_section=AsyncMock())
    state = DeepAgentState(task_plan=TaskPlan(goal="verify", tasks=[
        TodoItem(id="verify", content="Task verify", status=TodoStatus.COMPLETED),
    ]))
    ctx = SimpleNamespace(
        session=_session(), agent=SimpleNamespace(prompt_attachment_manager=manager, load_state=lambda _session: state),
    )
    try:
        await tool.invoke({"todos": [_todo()]}, session=ctx.session)
        await rail.after_task_iteration(ctx)
        await rail._publish_todo_snapshot(ctx)
        snapshot = json.loads(manager.add_section.await_args.kwargs["content"])
        assert snapshot == await tool.load_snapshot("session")
        assert snapshot["todos"][0]["status"] == "completed"
        assert gateway.files
        assert all(params["path"].startswith("/sandbox/todos/") for _method, params in gateway.calls)
    finally:
        rail.uninit(agent)


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_failed_conditional_create_leaves_no_partial_todo_file(tmp_path, monkeypatch):
    from openjiuwen.core.sys_operation.local import fs_operation as module
    tool = TodoWriteTool(tmp_path)

    def fail_publish(source, destination):
        raise OSError("atomic publish failed")

    monkeypatch.setattr(module.os, "link", fail_publish)
    with pytest.raises(BaseError, match="atomic publish failed"):
        await tool.invoke({"todos": [_todo()]}, session=_session())
    assert await tool.load_snapshot("session") is None
    assert list((tmp_path / "session").iterdir()) == []


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_conditional_todo_update_keeps_target_permission_checks(tmp_path, monkeypatch):
    from openjiuwen.core.sys_operation.local import fs_operation as module
    tool = TodoWriteTool(tmp_path)
    before = await tool.invoke({"todos": [_todo()]}, session=_session())
    target = tmp_path / "session" / "todo.json"
    original_access = module.os.access
    monkeypatch.setattr(
        module.os, "access", lambda path, mode: False if path == target else original_access(path, mode),
    )
    with pytest.raises(BaseError, match="Permission denied"):
        await tool.invoke({"todos": [], "revision": before["revision"]}, session=_session())
    assert await tool.load_snapshot("session") == before


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{}, {"description": ""}, {"description": "  "},
                                    {"description": None}, {"description": 1}])
async def test_new_todo_requires_details_without_partial_writes(tmp_path, fields):
    tool = TodoWriteTool(tmp_path)
    new = {"id": "weather", "content": "Forecast", "status": "pending", **fields}
    with pytest.raises(BaseError, match="description"):
        await tool.invoke({"todos": [new]}, session=_session())
    assert await tool.load_snapshot("session") is None
    before = await tool.invoke({"todos": [_todo()]}, session=_session())
    with pytest.raises(BaseError, match="description"):
        await tool.invoke({"todos": [_todo(status="completed"), new], "revision": before["revision"]},
                          session=_session())
    assert await tool.load_snapshot("session") == before
    assert (await tool.load_todos("session"))[0].description == "Check output"


@pytest.mark.usefixtures("close_todo_storage_locks")
@pytest.mark.asyncio
async def test_status_update_preserves_legacy_and_described_tasks(tmp_path):
    path = tmp_path / "session" / "todo.json"
    path.parent.mkdir()
    legacy = {"id": "old", "content": "Legacy", "status": "pending"}
    path.write_text(json.dumps([legacy, _todo()]), encoding="utf-8")
    tool = TodoWriteTool(tmp_path)
    snapshot = await tool.load_snapshot("session")
    snapshot["todos"][0]["status"] = "completed"
    await tool.invoke(snapshot, session=_session())
    saved = await tool.load_todos("session")
    assert saved[0].status == TodoStatus.COMPLETED
    assert [task.description for task in saved] == ["", "Check output"]
