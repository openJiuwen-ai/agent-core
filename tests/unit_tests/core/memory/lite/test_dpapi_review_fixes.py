# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.memory.lite import migrate_memory_lite_data_root, migrate_memory_lite_to_dpapi
from openjiuwen.core.memory.lite import dpapi_storage
from openjiuwen.core.memory.lite import migration as migration_module
from openjiuwen.core.memory.lite.coding_memory_tool_context import CodingMemoryToolContext
from openjiuwen.core.memory.lite.coding_memory_tool_ops import coding_memory_write_with_context
from openjiuwen.core.memory.lite.config import MemorySettings
from openjiuwen.core.memory.lite.dpapi_storage import (
    MemoryStorageConflictError,
    MemoryStorageWriteError,
    open_dpapi_database,
    protected_path,
    read_protected_markdown,
    read_protected_markdown_snapshot,
    write_protected_markdown,
)
from openjiuwen.core.memory.lite.manager import MemoryIndexManager
from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.memory.lite.memory_tool_ops import (
    edit_memory_with_context,
    read_memory_with_context,
    write_memory_with_context,
)
from openjiuwen.harness.rails.memory.coding_memory_rail import CodingMemoryRail
from openjiuwen.harness.rails.memory.memory_rail import MemoryRail


@pytest.fixture(autouse=True)
def deterministic_dpapi(monkeypatch):
    def protect(data: bytes, *, context=None, optional_entropy=None) -> bytes:
        material = (context or "").encode("utf-8") + (optional_entropy or b"")
        return hashlib.sha256(material).digest() + data[::-1]

    def unprotect(data: bytes, *, context=None, optional_entropy=None) -> bytes:
        material = (context or "").encode("utf-8") + (optional_entropy or b"")
        if len(data) < 32 or data[:32] != hashlib.sha256(material).digest():
            raise RuntimeError("DPAPI test double rejected context or ciphertext")
        return data[32:][::-1]

    monkeypatch.setattr(dpapi_storage, "protect_data", protect)
    monkeypatch.setattr(dpapi_storage, "unprotect_data", unprotect)


class FakeWorkspace:
    def __init__(self, root: Path, node_name: str = "memory", node_path: Path | None = None):
        self.root_path = str(root)
        self.node_name = node_name
        self.node_path = node_path or root / node_name
        self.node_path.mkdir(parents=True, exist_ok=True)

    def get_node_path(self, name: str):
        if name == self.node_name:
            return str(self.node_path)
        if name == "USER.md":
            return str(Path(self.root_path) / "USER.md")
        return None

    def get_directory(self, name: str):
        return {"daily_memory": "daily_memory", "MEMORY.md": "MEMORY.md"}.get(name)


class FakeFileSystem:
    async def read_file(self, path: str, line_range=None):
        content = Path(path).read_text(encoding="utf-8")
        if line_range is not None:
            first, last = line_range
            rows = content.split("\n")
            content = "\n".join(rows[first - 1:last if last >= 0 else None])
        return SimpleNamespace(data=SimpleNamespace(content=content))


class FakeSysOperation:
    def __init__(self):
        self._fs = FakeFileSystem()

    def fs(self):
        return self._fs


def make_settings(secure: bool, watch: bool = False) -> MemorySettings:
    return MemorySettings(
        sources=["memory"],
        store={"path": "memory.db", "vector": {"enabled": False}, "fts": {"enabled": True}},
        sync={
            "watch": watch,
            "watchDebounceMs": 60000,
            "onSearch": False,
            "onSessionStart": False,
            "intervalMinutes": 0,
        },
        dpapi_enabled=secure,
    )


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def envelope_header(path: Path) -> dict:
    payload = path.read_bytes()
    assert payload.startswith(dpapi_storage._ENVELOPE_MAGIC)
    return json.loads(payload[len(dpapi_storage._ENVELOPE_MAGIC):].decode("utf-8"))


def save_data_root_manifest(data_root: Path, memory_lite: dict) -> None:
    manifest = data_root / "agent" / ".secure-data-migration-v1.json"
    manifest.write_text(json.dumps({"memory_lite": memory_lite}), encoding="utf-8")


def create_legacy_database(path: Path, text: str = "legacy") -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE chunks (id TEXT PRIMARY KEY, text TEXT, embedding BLOB, updated_at INTEGER)")
        connection.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(id UNINDEXED, text)")
        connection.execute("INSERT INTO chunks VALUES (?, ?, ?, ?)", ("chunk-1", text, b"\x01\x02", 1234))
        connection.execute("INSERT INTO chunks_fts(rowid, id, text) VALUES (1, ?, ?)", ("chunk-1", text))
        connection.commit()
    finally:
        connection.close()


def coding_content(name: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {name} description\ntype: project\n---\n{body}"


@pytest.mark.asyncio
async def test_user_md_migration_edit_reopen_and_manifest_status(tmp_path):
    data_root = tmp_path
    workspace_root = data_root / "agent" / "workspace"
    memory_root = workspace_root / "memory"
    memory_root.mkdir(parents=True)
    user_md = workspace_root / "USER.md"
    memory_md = memory_root / "MEMORY.md"
    user_md.write_text("user-before-upgrade", encoding="utf-8")
    memory_md.write_text("ordinary-before-upgrade", encoding="utf-8")
    original_user_hash = file_hash(user_md)

    first = migrate_memory_lite_data_root(data_root=data_root)
    assert first["migrated"] == 2
    assert first["issues"] == []
    save_data_root_manifest(data_root, first["memory_lite"])
    old_user_protected_hash = next(
        item["protected_sha256"]
        for item in first["memory_lite"]["items"]
        if item["source_path"] == str(user_md)
    )

    workspace = FakeWorkspace(workspace_root)
    manager = MemoryIndexManager("user-secure", workspace, make_settings(True))
    await manager.initialize()
    ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True), manager=manager)
    original = await read_memory_with_context(ctx, "USER.md")
    assert original["content"] == "user-before-upgrade"
    edited = await edit_memory_with_context(ctx, "USER.md", "user-before-upgrade", "user-after-reopen")
    assert edited["success"] is True
    await manager.sync(reason="test")
    await manager.close()

    status = migrate_memory_lite_data_root(data_root=data_root, status_only=True)
    assert status["issues"] == []
    assert status["memory_lite"]["complete"] is True
    new_user_protected_hash = next(
        item["protected_sha256"]
        for item in status["memory_lite"]["items"]
        if item["source_path"] == str(user_md)
    )
    assert new_user_protected_hash != old_user_protected_hash
    assert file_hash(user_md) == original_user_hash

    reopened = MemoryIndexManager("user-reopened", workspace, make_settings(True))
    await reopened.initialize()
    reopened_ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True), manager=reopened)
    reread = await read_memory_with_context(reopened_ctx, "USER.md")
    assert reread["content"] == "user-after-reopen"
    results = await reopened.search("user-after-reopen")
    assert any("user-after-reopen" in result["snippet"] for result in results)
    await reopened.close()


def test_manifest_lineage_allows_secure_evolution_but_not_source_changes(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    markdown = memory_root / "MEMORY.md"
    database = memory_root / "memory.db"
    markdown.write_text("legacy-source", encoding="utf-8")
    create_legacy_database(database, "legacy-database")
    first = migrate_memory_lite_to_dpapi(memory_root=memory_root)
    history = first.to_dict()
    old_hashes = {item.source_path: item.protected_sha256 for item in first.items}

    write_protected_markdown(str(markdown), str(memory_root), "secure-evolution")
    connection = open_dpapi_database(str(database), str(memory_root))
    connection.execute("UPDATE chunks SET text = 'secure-database-evolution' WHERE id = 'chunk-1'")
    connection.commit()
    connection.close()

    status = migrate_memory_lite_to_dpapi(memory_root=memory_root, history=history, status_only=True)
    assert status.complete
    for item in status.items:
        assert item.protected_sha256 != old_hashes[item.source_path]
    previous_conflict = json.loads(json.dumps(history))
    for item in previous_conflict["items"]:
        item["status"] = "conflict"
    recovered = migrate_memory_lite_to_dpapi(
        memory_root=memory_root, history=previous_conflict, status_only=True
    )
    assert recovered.complete

    without_history = migrate_memory_lite_to_dpapi(memory_root=memory_root, status_only=True)
    assert not without_history.complete
    assert {item.status for item in without_history.items} == {"conflict"}

    markdown.write_text("legacy-source-was-changed", encoding="utf-8")
    changed = migrate_memory_lite_to_dpapi(memory_root=memory_root, history=history, status_only=True)
    assert not changed.complete
    assert any(item.status == "conflict" for item in changed.items)


def test_database_migration_waits_for_commit_lock_and_preserves_newer_write(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    create_legacy_database(database, "before-locked-commit")
    first = migrate_memory_lite_to_dpapi(memory_root=memory_root)
    history = first.to_dict()
    connection = open_dpapi_database(str(database), str(memory_root))
    connection._commit_lock.acquire()
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(
                migrate_memory_lite_to_dpapi,
                memory_root=memory_root,
                history=history,
            )
            time.sleep(0.15)
            assert not pending.done()
            connection.execute("UPDATE chunks SET text = 'after-locked-commit' WHERE id = 'chunk-1'")
            connection.commit()
            connection._commit_lock.release()
            migrated = pending.result(timeout=5)
        assert migrated.complete
        assert migrated.items[0].protected_sha256 == file_hash(Path(protected_path(database)))
    finally:
        if connection._commit_lock.is_locked:
            connection._commit_lock.release()
        connection.close()

    reopened = open_dpapi_database(str(database), str(memory_root))
    try:
        assert reopened.execute("SELECT text FROM chunks WHERE id = 'chunk-1'").fetchone()["text"] == "after-locked-commit"
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_nested_coding_memory_top_migration_commit_and_reopen(tmp_path):
    workspace_root = tmp_path / "agent" / "workspace"
    coding_root = workspace_root / "coding_memory"
    project_root = coding_root / "project-a"
    project_root.mkdir(parents=True)
    source = project_root / "old.md"
    source.write_text(coding_content("old", "nested-before-upgrade"), encoding="utf-8")
    workspace = FakeWorkspace(workspace_root, "coding_memory", project_root)

    old_manager = MemoryIndexManager("nested-old", workspace, make_settings(False), node_name="coding_memory")
    old_manager.sys_operation = FakeSysOperation()
    await old_manager.initialize()
    await old_manager.close()
    original_hashes = {source: file_hash(source), project_root / "memory.db": file_hash(project_root / "memory.db")}

    migrated = migrate_memory_lite_to_dpapi(coding_memory_root=coding_root)
    assert migrated.complete
    manager = MemoryIndexManager("nested-secure", workspace, make_settings(True), node_name="coding_memory")
    await manager.initialize()
    ctx = CodingMemoryToolContext(
        workspace=workspace,
        settings=make_settings(True),
        coding_memory_dir=str(project_root),
        manager=manager,
        node_name="coding_memory",
    )
    written = await coding_memory_write_with_context(
        ctx, "old.md", coding_content("old", "nested-after-upgrade")
    )
    assert written["success"] is True
    await manager.sync(reason="test")
    results = await manager.search("nested-after-upgrade")
    assert any("nested-after-upgrade" in result["snippet"] for result in results)
    await manager.close()

    reopened = MemoryIndexManager("nested-reopened", workspace, make_settings(True), node_name="coding_memory")
    await reopened.initialize()
    results = await reopened.search("nested-after-upgrade")
    assert any("nested-after-upgrade" in result["snippet"] for result in results)
    await reopened.close()
    for path, original_hash in original_hashes.items():
        assert file_hash(path) == original_hash


@pytest.mark.parametrize("after_replace", [False, True])
@pytest.mark.parametrize("force_sql_fallback", [False, True], ids=["native-binary", "forced-sql"])
def test_commit_failure_requires_reload_and_restores_verified_state(
    tmp_path, monkeypatch, after_replace, force_sql_fallback
):
    if force_sql_fallback:
        monkeypatch.setattr(dpapi_storage, "_sqlite_serialize_api_available", lambda: False)
        monkeypatch.setattr(dpapi_storage, "_sqlite_deserialize_api_available", lambda: False)
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    create_legacy_database(database, "before-failure")
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete
    original_source_hash = file_hash(database)
    original_write = dpapi_storage._write_envelope_atomic

    def failing_write(*args, **kwargs):
        if after_replace:
            original_write(*args, **kwargs)
        raise OSError("simulated durable write failure")

    monkeypatch.setattr(dpapi_storage, "_write_envelope_atomic", failing_write)
    connection = open_dpapi_database(str(database), str(memory_root))
    connection.execute("UPDATE chunks SET text = 'failed-update' WHERE id = 'chunk-1'")
    with pytest.raises(MemoryStorageWriteError):
        connection.commit()
    assert connection._state == "needs_reload"
    with pytest.raises(MemoryStorageConflictError):
        connection.execute("UPDATE chunks SET text = 'must-not-follow' WHERE id = 'chunk-1'")

    monkeypatch.setattr(dpapi_storage, "_write_envelope_atomic", original_write)
    connection.reload()
    current = connection.execute("SELECT text FROM chunks WHERE id = 'chunk-1'").fetchone()["text"]
    assert current == ("failed-update" if after_replace else "before-failure")
    connection.execute("UPDATE chunks SET text = 'final-verified-update' WHERE id = 'chunk-1'")
    connection.commit()
    connection.close()

    reopened = open_dpapi_database(str(database), str(memory_root))
    try:
        assert reopened.execute("SELECT text FROM chunks WHERE id = 'chunk-1'").fetchone()["text"] == "final-verified-update"
    finally:
        reopened.close()
    assert file_hash(database) == original_source_hash


@pytest.mark.asyncio
async def test_manager_failed_sync_stays_dirty_and_recovers(tmp_path, monkeypatch):
    workspace = FakeWorkspace(tmp_path)
    source = workspace.node_path / "MEMORY.md"
    source.write_text("manager-before-failure", encoding="utf-8")
    assert migrate_memory_lite_to_dpapi(memory_root=workspace.node_path).complete
    manager = MemoryIndexManager("failure-manager", workspace, make_settings(True))
    await manager.initialize()
    ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True), manager=manager)
    assert (await write_memory_with_context(ctx, "new.md", "manager-after-failure"))["success"] is True
    assert manager.dirty is True

    original_write = dpapi_storage._write_envelope_atomic
    monkeypatch.setattr(
        dpapi_storage,
        "_write_envelope_atomic",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("always fails")),
    )
    with pytest.raises(MemoryStorageWriteError):
        await manager.sync(reason="test")
    assert manager.dirty is True

    monkeypatch.setattr(dpapi_storage, "_write_envelope_atomic", original_write)
    await manager.sync(reason="test")
    assert manager.dirty is False
    results = await manager.search("manager-after-failure")
    assert any("manager-after-failure" in result["snippet"] for result in results)
    await manager.close()


@pytest.mark.asyncio
async def test_two_managers_refresh_retry_and_search_without_manual_dirty(tmp_path):
    workspace = FakeWorkspace(tmp_path)
    source = workspace.node_path / "MEMORY.md"
    source.write_text("shared-initial", encoding="utf-8")
    assert migrate_memory_lite_to_dpapi(memory_root=workspace.node_path).complete
    first = MemoryIndexManager("first", workspace, make_settings(True))
    second = MemoryIndexManager("second", workspace, make_settings(True))
    await first.initialize()
    await second.initialize()
    first_ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True), manager=first)
    second_ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True), manager=second)

    await write_memory_with_context(first_ctx, "first.md", "first-manager-shared-write")
    await first.sync(reason="test")
    assert second.dirty is False
    second_results = await second.search("first-manager-shared-write")
    assert any("first-manager-shared-write" in result["snippet"] for result in second_results)

    await write_memory_with_context(second_ctx, "second.md", "second-manager-shared-write")
    await second.sync(reason="test")
    assert second.dirty is False
    first_results = await first.search("second-manager-shared-write")
    assert any("second-manager-shared-write" in result["snippet"] for result in first_results)
    await first.close()
    await second.close()


def test_markdown_shared_lock_expected_hash_and_concurrent_append(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    source = memory_root / "MEMORY.md"
    source.write_text("base", encoding="utf-8")
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete
    _, expected_hash = read_protected_markdown_snapshot(str(source), str(memory_root))
    write_protected_markdown(str(source), str(memory_root), "newer-writer")
    with pytest.raises(MemoryStorageConflictError):
        write_protected_markdown(
            str(source),
            str(memory_root),
            "stale-writer",
            expected_protected_sha256=expected_hash,
        )

    write_protected_markdown(str(source), str(memory_root), "base")
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [
            executor.submit(
                write_protected_markdown,
                str(source),
                str(memory_root),
                f"line-{index}",
                append=True,
                prepend_newline=True,
            )
            for index in range(8)
        ]
        for future in futures:
            future.result()
    lines = read_protected_markdown(str(source), str(memory_root)).split("\n")
    assert lines[0] == "base"
    assert set(lines[1:]) == {f"line-{index}" for index in range(8)}


def test_v2_omits_plaintext_hash_and_reads_early_v2(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    source = memory_root / "MEMORY.md"
    source.write_text("no-offline-oracle", encoding="utf-8")
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete
    encrypted_path = Path(protected_path(source))
    header = envelope_header(encrypted_path)
    assert "plaintext_sha256" not in header

    header["plaintext_sha256"] = hashlib.sha256(b"no-offline-oracle").hexdigest()
    encrypted_path.write_bytes(dpapi_storage._ENVELOPE_MAGIC + json.dumps(header).encode("utf-8"))
    assert read_protected_markdown(str(source), str(memory_root)) == "no-offline-oracle"
    write_protected_markdown(str(source), str(memory_root), "new-v2-without-oracle")
    assert "plaintext_sha256" not in envelope_header(encrypted_path)


def test_wal_change_during_snapshot_is_detected(tmp_path, monkeypatch):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    connection = sqlite3.connect(database)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.execute("CREATE TABLE chunks (id TEXT, text TEXT)")
        connection.execute("INSERT INTO chunks VALUES ('1', 'initial')")
        connection.commit()
        original_read = migration_module._read_sqlite_image
        attempts = 0

        def changing_read(path):
            nonlocal attempts
            image = original_read(path)
            attempts += 1
            connection.execute("INSERT INTO chunks VALUES (?, ?)", (str(attempts), f"change-{attempts}"))
            connection.commit()
            return image

        monkeypatch.setattr(migration_module, "_read_sqlite_image", changing_read)
        result = migrate_memory_lite_to_dpapi(memory_root=memory_root)
        assert not result.complete
        assert result.items[0].status == "conflict"
        assert attempts == 3
        assert not Path(protected_path(database)).exists()
    finally:
        connection.close()


@pytest.mark.parametrize("force_sql_fallback", [False, True], ids=["native-binary", "forced-sql"])
def test_real_sqlite_vec_deserialize_commit_and_reopen(tmp_path, monkeypatch, force_sql_fallback):
    sqlite_vec = pytest.importorskip("sqlite_vec")
    if force_sql_fallback:
        monkeypatch.setattr(dpapi_storage, "_sqlite_serialize_api_available", lambda: False)
        monkeypatch.setattr(dpapi_storage, "_sqlite_deserialize_api_available", lambda: False)
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    legacy = sqlite3.connect(database)
    try:
        legacy.enable_load_extension(True)
        sqlite_vec.load(legacy)
        legacy.enable_load_extension(False)
        legacy.execute("CREATE TABLE chunks (id TEXT, text TEXT)")
        legacy.execute("CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[2])")
        legacy.execute("INSERT INTO chunks VALUES ('first', 'vector-first')")
        legacy.execute(
            "INSERT INTO chunks_vec(rowid, embedding) VALUES (1, vec_f32(?))",
            (struct.pack("<2f", 1.0, 0.0),),
        )
        legacy.commit()
    finally:
        legacy.close()
    original_hash = file_hash(database)
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete

    def load_secure():
        secure = open_dpapi_database(str(database), str(memory_root))
        secure.enable_load_extension(True)
        sqlite_vec.load(secure)
        secure.enable_load_extension(False)
        return secure

    connection = load_secure()
    try:
        row = connection.execute(
            "SELECT rowid, vec_distance_cosine(embedding, vec_f32(?)) AS distance "
            "FROM chunks_vec ORDER BY distance LIMIT 1",
            (struct.pack("<2f", 1.0, 0.0),),
        ).fetchone()
        assert row["rowid"] == 1
        connection.execute("INSERT INTO chunks VALUES ('second', 'vector-second')")
        connection.execute(
            "INSERT INTO chunks_vec(rowid, embedding) VALUES (2, vec_f32(?))",
            (struct.pack("<2f", 0.0, 1.0),),
        )
        connection.commit()
    finally:
        connection.close()

    reopened = load_secure()
    try:
        rows = reopened.execute(
            "SELECT rowid, vec_distance_cosine(embedding, vec_f32(?)) AS distance "
            "FROM chunks_vec ORDER BY distance LIMIT 2",
            (struct.pack("<2f", 0.0, 1.0),),
        ).fetchall()
        assert [row["rowid"] for row in rows] == [2, 1]
        assert reopened.execute("SELECT count(*) FROM chunks_vec").fetchone()[0] == 2
    finally:
        reopened.close()
    assert file_hash(database) == original_hash


@pytest.mark.asyncio
async def test_atomic_rename_watcher_and_tool_schedule_without_manual_dirty(tmp_path):
    pytest.importorskip("watchdog.observers")
    workspace = FakeWorkspace(tmp_path)
    source = workspace.node_path / "MEMORY.md"
    source.write_text("watch-initial", encoding="utf-8")
    assert migrate_memory_lite_to_dpapi(memory_root=workspace.node_path).complete
    manager = MemoryIndexManager("watch-manager", workspace, make_settings(True, watch=True))
    await manager.initialize()
    manager.watcher_initialized = True
    events = []
    original_schedule = manager.schedule_watch_sync

    def record_schedule(path=None, event_type=None):
        events.append(event_type)
        original_schedule(path, event_type)

    manager.schedule_watch_sync = record_schedule
    write_protected_markdown(str(workspace.node_path / "watched.md"), str(workspace.node_path), "watch-rename")
    for _ in range(50):
        if "moved" in events:
            break
        await asyncio.sleep(0.05)
    assert "moved" in events
    assert manager.dirty is True
    await manager.sync(reason="test")
    results = await manager.search("watch-rename")
    assert any("watch-rename" in result["snippet"] for result in results)
    await manager.close()


def test_memory_settings_preserves_legacy_positional_order():
    settings = MemorySettings("model-x", ["memory"], [], {}, {}, {}, {}, {})
    assert settings.model == "model-x"
    assert settings.sources == ["memory"]
    assert settings.dpapi_enabled is None


@pytest.mark.asyncio
async def test_rails_use_secure_readers_and_never_fallback_to_plaintext(tmp_path):
    workspace = FakeWorkspace(tmp_path)
    daily_dir = workspace.node_path / "daily_memory"
    daily_dir.mkdir()
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    daily = daily_dir / f"{today}.md"
    daily.write_text("legacy-daily-must-not-fallback", encoding="utf-8")
    assert migrate_memory_lite_to_dpapi(memory_root=workspace.node_path).complete

    memory_rail = object.__new__(MemoryRail)
    memory_rail.workspace = workspace
    memory_rail.sys_operation = None
    memory_rail._tool_ctx = SimpleNamespace(settings=make_settings(True))
    loaded = await memory_rail._load_recent_daily_memory()
    assert "legacy-daily-must-not-fallback" in loaded
    Path(protected_path(daily)).write_bytes(b"corrupt")
    assert await memory_rail._load_recent_daily_memory() is None

    coding_dir = tmp_path / "coding_memory"
    coding_dir.mkdir()
    note = coding_dir / "note.md"
    note.write_text(coding_content("note", "coding-rail-secure-recall"), encoding="utf-8")
    index = coding_dir / "MEMORY.md"
    index.write_text("- [note](note.md)", encoding="utf-8")
    assert migrate_memory_lite_to_dpapi(coding_memory_root=coding_dir).complete
    coding_rail = object.__new__(CodingMemoryRail)
    coding_rail.workspace = FakeWorkspace(tmp_path, "coding_memory", coding_dir)
    coding_rail._coding_memory_dir = str(coding_dir)
    coding_rail.sys_operation = None
    coding_rail._tool_ctx = SimpleNamespace(settings=make_settings(True))

    class Manager:
        async def search(self, query, opts=None):
            return [{"path": "note.md"}]

    coding_rail._manager = Manager()
    assert "note.md" in await coding_rail._read_memory_index()
    recalled, total = await coding_rail._auto_recall("coding-rail")
    assert "coding-rail-secure-recall" in recalled
    assert total == 1
    Path(protected_path(note)).write_bytes(b"corrupt")
    Path(protected_path(index)).write_bytes(b"corrupt")
    assert await coding_rail._read_memory_index() == ""
    assert await coding_rail._read_file_safe(str(note)) == ""
